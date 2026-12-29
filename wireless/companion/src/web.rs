//! The page for the phone, on the car's own Wi-Fi. See docs/wireless-carplay/COMPANION.md.
//!
//! It only answers on the hotspot's address, while the driver has it open from the MMI, and only
//! does the few things listed in `answer`. No request names a file or a command.

use crate::access::{Access, Login};
use crate::http::Request;
use crate::report;
use crate::update::{Refused, Updates};
use std::io::{ErrorKind, Result};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread::{Builder, JoinHandle};
use std::time::{Duration, Instant};

const PAGE: &[u8] = include_bytes!("page.html");
const PORT: u16 = 8080;
/// Written by wireless_autoconf. Only the address of the hotspot is taken from it.
const WIRELESS_ENV: &str = "/mnt/persist/carplay/wireless_carplay.env";
const USUAL_ADDRESS: &str = "10.173.189.1";
const CONNECTIONS: usize = 8;
const SETTINGS_BYTES: usize = 64 * 1024;
const MANIFEST_BYTES: u64 = 256 * 1024;
const POLL: Duration = Duration::from_millis(100);
/// The menu answers from the HMI's own thread, which is sometimes busy.
const MENU_ANSWER: Duration = Duration::from_secs(5);

pub struct Web {
    report_script: String,
    updates: Updates,
    /// Sends a line to the menu.
    tell: Box<dyn Fn(&str) + Send + Sync>,
    state: Mutex<State>,
    /// One question to the menu at a time.
    asking: Mutex<()>,
    settings: Mutex<Settings>,
    answered: Condvar,
    server: Mutex<Option<JoinHandle<()>>>,
    connections: AtomicUsize,
}

#[derive(Default)]
struct State {
    access: Option<Access>,
    address: String,
    report: Report,
}

/// The rows of the CarPlay menu, as the menu last sent them. It is the only one that stores and
/// checks a setting; here they only pass through.
#[derive(Default)]
struct Settings {
    receiving: String,
    rows: String,
    answers: u32,
}

#[derive(Default)]
enum Report {
    #[default]
    None,
    Busy,
    Ready(Arc<Vec<u8>>),
    Failed,
}

impl Web {
    pub fn new(
        report_script: String,
        updates: Updates,
        tell: impl Fn(&str) + Send + Sync + 'static,
    ) -> Arc<Self> {
        Arc::new(Self {
            report_script,
            updates,
            tell: Box::new(tell),
            state: Mutex::default(),
            asking: Mutex::default(),
            settings: Mutex::default(),
            answered: Condvar::new(),
            server: Mutex::default(),
            connections: AtomicUsize::new(0),
        })
    }

    pub fn open(self: &Arc<Self>) {
        let mut server = self.server.lock().unwrap();
        let open = {
            let mut state = self.state();
            let address = state.address.clone();
            state.access = state.access.take().filter(|access| access.is_open(Instant::now()));
            state.access.as_ref().map(|access| format!("page=open {address} {}", access.code()))
        };
        if let Some(text) = open {
            return (self.tell)(&text);
        }
        if let Some(previous) = server.take() {
            let _ = previous.join();
        }
        match self.start() {
            Ok(started) => *server = Some(started),
            Err(error) => {
                eprintln!("[companion] page: {error}");
                let word = if error.kind() == ErrorKind::AddrNotAvailable { "page=no_hotspot" } else { "page=failed" };
                (self.tell)(word);
            }
        }
    }

    pub fn close(&self) {
        self.state().access = None; // the server thread sees it and says "closed"
    }

    /// A line of the menu's answer to `settings` or `set`.
    pub fn settings_row(&self, line: &str) {
        let mut settings = self.settings.lock().unwrap();
        if line == "rows=end" {
            settings.rows = std::mem::take(&mut settings.receiving);
            settings.answers = settings.answers.wrapping_add(1);
            self.answered.notify_all();
        } else if let Some(row) = line.strip_prefix("row=")
            && settings.receiving.len() < SETTINGS_BYTES
        {
            settings.receiving.push_str(row);
            settings.receiving.push('\n');
        }
    }

    /// Asks the menu and waits for its rows.
    fn ask_settings(&self, question: &str) -> Option<String> {
        let _one = self.asking.lock().unwrap();
        let mut settings = self.settings.lock().unwrap();
        settings.receiving.clear();
        let before = settings.answers;
        (self.tell)(question);
        let (settings, waited) =
            self.answered.wait_timeout_while(settings, MENU_ANSWER, |settings| settings.answers == before).unwrap();
        (!waited.timed_out()).then(|| settings.rows.clone())
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap()
    }

    fn start(self: &Arc<Self>) -> Result<JoinHandle<()>> {
        let listener = TcpListener::bind(address())?;
        listener.set_nonblocking(true)?;
        let address = listener.local_addr()?.to_string();
        let access = Access::open(Instant::now())?;
        let text = format!("page=open {address} {}", access.code());
        *self.state() = State { access: Some(access), address, report: Report::None };
        let web = Arc::clone(self);
        let server = Builder::new().name("page".into()).spawn(move || web.serve(&listener));
        match &server {
            Ok(_) => (self.tell)(&text),
            Err(_) => *self.state() = State::default(),
        }
        server
    }

    fn serve(self: &Arc<Self>, listener: &TcpListener) {
        while self.state().access.as_ref().is_some_and(|access| access.is_open(Instant::now())) {
            match listener.accept() {
                Ok((stream, from)) => self.receive(stream, from),
                Err(_) => std::thread::sleep(POLL),
            }
        }
        *self.state() = State::default();
        (self.tell)("page=closed");
    }

    fn receive(self: &Arc<Self>, stream: TcpStream, from: SocketAddr) {
        // An accepted socket inherits non-blocking mode on BSD's network stack, which QNX uses.
        if stream.set_nonblocking(false).is_err() {
            return;
        }
        if self.connections.fetch_add(1, Ordering::SeqCst) >= CONNECTIONS {
            self.connections.fetch_sub(1, Ordering::SeqCst);
            return;
        }
        let web = Arc::clone(self);
        let started = Builder::new().name("request".into()).spawn(move || {
            let result = Request::read(stream).and_then(|request| match request {
                Some(mut request) => web.answer(&mut request),
                None => Ok(()),
            });
            if let Err(error) = result {
                eprintln!("[companion] {from}: {error}");
            }
            web.connections.fetch_sub(1, Ordering::SeqCst);
        });
        if started.is_err() {
            self.connections.fetch_sub(1, Ordering::SeqCst);
        }
    }

    /// Everything a phone can ask for.
    fn answer(self: &Arc<Self>, request: &mut Request) -> Result<()> {
        // A page of another site whose name was made to point here.
        if request.host != self.state().address {
            return request.reply_text(421, "wrong host");
        }
        let (method, path) = (request.method.clone(), request.path.clone());
        if (method.as_str(), path.as_str()) == ("GET", "/") {
            return request.reply(200, "text/html; charset=utf-8", PAGE);
        }
        let Some(session) = request.session.clone() else {
            return request.reply_text(403, "no session");
        };
        if (method.as_str(), path.as_str()) == ("POST", "/api/login") {
            return self.login(request);
        }
        let now = Instant::now();
        {
            let mut state = self.state();
            match state.access.as_mut() {
                Some(access) if access.allows(&session, now) => {
                    // The page asks for these by itself: that is not someone using it.
                    if !matches!((method.as_str(), path.as_str()), ("GET", "/api/status" | "/api/settings")) {
                        access.used(now);
                    }
                }
                _ => {
                    drop(state);
                    return request.reply_text(403, "no session");
                }
            }
        }
        match (method.as_str(), path.as_str()) {
            ("GET", "/api/status") => {
                let word = self.state().report.word();
                request.reply_text(200, &format!("report={word}\nupdate={}\n", self.updates.installed()))
            }
            ("GET", "/api/settings") => self.settings(request, "settings"),
            ("POST", "/api/settings") => match change(&request.text(32)?) {
                Some(line) => self.settings(request, &line),
                None => request.reply_text(400, "not a setting"),
            },
            ("POST", "/api/report") => self.start_report(request),
            ("GET", "/api/report.zip") => {
                let zip = match &self.state().report {
                    Report::Ready(zip) => Some(Arc::clone(zip)),
                    _ => None,
                };
                match zip {
                    Some(zip) => request.reply(200, "application/zip", &zip),
                    None => request.reply_text(404, "no report"),
                }
            }
            ("POST", "/api/update") => {
                let text = request.text(MANIFEST_BYTES)?;
                update(request, self.updates.begin(&text))
            }
            ("POST", "/api/update/ready") => update(request, self.updates.finish()),
            ("POST", path) if path.starts_with("/api/update/") => {
                let index = path["/api/update/".len()..].parse().unwrap_or(usize::MAX);
                let length = request.length;
                let mut body = request.body();
                let result = self.updates.receive(index, length, &mut body);
                // A browser only reads the answer once it has sent everything.
                std::io::copy(&mut body, &mut std::io::sink())?;
                drop(body);
                update(request, result)
            }
            ("POST", "/api/close") => {
                request.reply_text(200, "closed")?;
                self.close();
                Ok(())
            }
            _ => request.reply_text(404, "unknown request"),
        }
    }

    fn login(&self, request: &mut Request) -> Result<()> {
        let code = request.text(16)?;
        let login = match self.state().access.as_mut() {
            Some(access) => access.login(code.trim(), Instant::now())?,
            None => Login::Refused(0),
        };
        match login {
            Login::Accepted(session) => request.reply_text(200, &session),
            Login::Refused(left) => request.reply_text(403, &format!("tries={left}")),
        }
    }

    fn settings(&self, request: &Request, question: &str) -> Result<()> {
        match self.ask_settings(question) {
            Some(rows) => request.reply_text(200, &rows),
            None => request.reply_text(504, "the menu does not answer"),
        }
    }

    fn start_report(self: &Arc<Self>, request: &Request) -> Result<()> {
        {
            let mut state = self.state();
            if matches!(state.report, Report::Busy) {
                drop(state);
                return request.reply_text(409, "busy");
            }
            state.report = Report::Busy;
        }
        let web = Arc::clone(self);
        let started = Builder::new().name("phone report".into()).spawn(move || {
            let zip = report::zip(&web.report_script);
            let mut state = web.state();
            // Closed, or opened again, in the meantime: nobody waits for this one.
            if matches!(state.report, Report::Busy) {
                state.report = zip.map_or(Report::Failed, |zip| Report::Ready(Arc::new(zip)));
            }
        });
        if started.is_err() {
            self.state().report = Report::Failed;
        }
        request.reply_text(202, "started")
    }
}

impl Report {
    fn word(&self) -> &'static str {
        match self {
            Report::None => "none",
            Report::Busy => "busy",
            Report::Ready(_) => "ready",
            Report::Failed => "failed",
        }
    }
}

fn update(request: &Request, result: std::result::Result<(), Refused>) -> Result<()> {
    match result {
        Ok(()) => request.reply_text(200, "ok"),
        Err(word) => request.reply_text(409, word),
    }
}

/// `ID=VALUE` from the page. The menu decides whether that setting can take that value.
fn change(text: &str) -> Option<String> {
    let (id, value) = text.split_once('=')?;
    let (id, value): (u32, u8) = (id.parse().ok()?, value.parse().ok()?);
    Some(format!("set {id} {value}"))
}

fn address() -> String {
    std::env::var("CP_PAGE_ADDR").unwrap_or_else(|_| {
        let env = std::fs::read_to_string(WIRELESS_ENV).unwrap_or_default();
        format!("{}:{PORT}", hotspot(&env))
    })
}

fn hotspot(env: &str) -> String {
    env.lines()
        .find_map(|line| line.trim_start_matches("export ").strip_prefix("CP_IP_ADDRESS="))
        .map(|value| value.trim_matches(['\'', '"', ' ', '\r']))
        .and_then(|value| value.parse::<std::net::Ipv4Addr>().ok())
        .filter(|address| address.is_private())
        .map_or_else(|| USUAL_ADDRESS.into(), |address| address.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_change_is_two_numbers() {
        assert_eq!(change("2500514=2").unwrap(), "set 2500514 2");
        for bad in ["", "2500514", "=1", "1=", "1=-1", "1=2=3", "1=2\nreport", "a=1", "1=256", "99999999999=1"] {
            assert!(change(bad).is_none(), "{bad}");
        }
    }

    #[test]
    fn only_a_private_address_is_taken_from_the_wireless_settings() {
        assert_eq!(hotspot("CP_SSID='x'\nCP_IP_ADDRESS='10.1.2.3'\n"), "10.1.2.3");
        assert_eq!(hotspot("export CP_IP_ADDRESS=192.168.0.1\n"), "192.168.0.1");
        for other in ["", "CP_IP_ADDRESS=0.0.0.0\n", "CP_IP_ADDRESS=8.8.8.8\n", "CP_IP_ADDRESS=x\n"] {
            assert_eq!(hotspot(other), USUAL_ADDRESS);
        }
    }
}
