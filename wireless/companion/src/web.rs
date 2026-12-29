//! The page for the phone, on the car's own Wi-Fi. See docs/wireless-carplay/COMPANION.md.
//!
//! It only answers on the hotspot's address, while the driver has it open from the MMI, and only
//! does the few things listed in `answer`. No request names a file or a command.

use crate::access::{Access, Login};
use crate::http::Request;
use crate::report;
use std::io::{ErrorKind, Result};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::{Builder, JoinHandle};
use std::time::{Duration, Instant};

const PAGE: &[u8] = include_bytes!("page.html");
const PORT: u16 = 8080;
/// Written by wireless_autoconf. Only the address of the hotspot is taken from it.
const WIRELESS_ENV: &str = "/mnt/persist/carplay/wireless_carplay.env";
const USUAL_ADDRESS: &str = "10.173.189.1";
const CONNECTIONS: usize = 8;
const POLL: Duration = Duration::from_millis(100);

pub struct Web {
    report_script: String,
    /// Tells the menu: `open ADDRESS CODE`, `closed`, `no_hotspot` or `failed`.
    tell: Box<dyn Fn(&str) + Send + Sync>,
    state: Mutex<State>,
    server: Mutex<Option<JoinHandle<()>>>,
    connections: AtomicUsize,
}

#[derive(Default)]
struct State {
    access: Option<Access>,
    address: String,
    report: Report,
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
    pub fn new(report_script: String, tell: impl Fn(&str) + Send + Sync + 'static) -> Arc<Self> {
        Arc::new(Self {
            report_script,
            tell: Box::new(tell),
            state: Mutex::default(),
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
            state.access.as_ref().map(|access| format!("open {address} {}", access.code()))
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
                let word = if error.kind() == ErrorKind::AddrNotAvailable { "no_hotspot" } else { "failed" };
                (self.tell)(word);
            }
        }
    }

    pub fn close(&self) {
        self.state().access = None; // the server thread sees it and says "closed"
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap()
    }

    fn start(self: &Arc<Self>) -> Result<JoinHandle<()>> {
        let listener = TcpListener::bind(address())?;
        listener.set_nonblocking(true)?;
        let address = listener.local_addr()?.to_string();
        let access = Access::open(Instant::now())?;
        let text = format!("open {address} {}", access.code());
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
        (self.tell)("closed");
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
                    // The page asks for the status by itself: that is not someone using it.
                    if path != "/api/status" {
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
                request.reply_text(200, &format!("report={word}\n"))
            }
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
    fn only_a_private_address_is_taken_from_the_wireless_settings() {
        assert_eq!(hotspot("CP_SSID='x'\nCP_IP_ADDRESS='10.1.2.3'\n"), "10.1.2.3");
        assert_eq!(hotspot("export CP_IP_ADDRESS=192.168.0.1\n"), "192.168.0.1");
        for other in ["", "CP_IP_ADDRESS=0.0.0.0\n", "CP_IP_ADDRESS=8.8.8.8\n", "CP_IP_ADDRESS=x\n"] {
            assert_eq!(hotspot(other), USUAL_ADDRESS);
        }
    }
}
