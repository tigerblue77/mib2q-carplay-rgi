//! carplay-companion: does for the CarPlay menu what the HMI's Java cannot do itself.
//!
//! The menu (`CompanionServer.java`, 127.0.0.1:19812) gives it work, one word per line, and it waits
//! on that socket when there is nothing to do. It has another input only while the driver has the
//! page for the phone open (`web`).
//!
//!   from the menu   `report`        save the logs on the SD card
//!                   `open`, `close` the page for the phone
//!                   `row=...`       a row of the settings, up to `rows=end` (`PhoneSettings.java`)
//!   to the menu     `report=WORD`   busy, saved, no_card or failed
//!                   `page=WORD`     `open ADDRESS CODE`, closed, no_hotspot or failed
//!                   `settings`      asks for the rows
//!                   `set ID VALUE`  changes one, then the same answer

mod access;
mod http;
mod process;
mod report;
mod signature;
mod update;
mod web;
mod zip;

use report::Report;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use update::Updates;
use web::Web;

const MENU: &str = "127.0.0.1:19812";
const REPORT_SCRIPT: &str = "/mnt/app/root/hooks/carplay_report.sh";
/// Written by the installer: the version that runs.
const BUILD_INFO: &str = "/mnt/app/root/hooks/carplay_build.txt";
const ALLOWED_SIGNERS: &str = include_str!("../../../deploy/release/allowed_signers");
const RECONNECT: Duration = Duration::from_secs(1);
const LINE_BYTES: u64 = 8 * 1024;

struct Companion {
    report_script: String,
    menu: Arc<Mutex<Link>>,
    web: Arc<Web>,
}

#[derive(Default)]
struct Link {
    stream: Option<TcpStream>,
    report: Option<Report>,
}

impl Companion {
    /// Remembers the state of the report and tells the menu, now or when it comes back.
    fn tell(&self, report: Report) {
        let mut link = self.menu.lock().unwrap();
        link.report = Some(report);
        link.send();
    }

    fn save_report(self: &Arc<Self>) {
        if self.menu.lock().unwrap().report == Some(Report::Busy) {
            return;
        }
        self.tell(Report::Busy);
        let companion = Arc::clone(self);
        let started = std::thread::Builder::new()
            .name("report".into())
            .spawn(move || companion.tell(report::save(&companion.report_script)));
        if started.is_err() {
            self.tell(Report::Failed);
        }
    }

    /// Follows one connection to the menu until it closes.
    fn serve(self: &Arc<Self>, stream: TcpStream) -> std::io::Result<()> {
        stream.set_nodelay(true)?;
        {
            let mut link = self.menu.lock().unwrap();
            link.stream = Some(stream.try_clone()?);
            link.send();
        }
        let mut reader = BufReader::new(stream);
        let mut line = String::new();
        while reader.by_ref().take(LINE_BYTES).read_line(&mut line)? > 0 {
            match line.trim() {
                "report" => self.save_report(),
                "open" => self.web.open(),
                "close" => self.web.close(),
                row if row.starts_with("row") => self.web.settings_row(line.trim_end_matches(['\r', '\n'])),
                other => eprintln!("[companion] unknown request {other:?}"),
            }
            line.clear();
        }
        Ok(())
    }
}

impl Link {
    fn say(&mut self, line: &str) {
        if let Some(stream) = self.stream.as_mut()
            && stream.write_all(format!("{line}\n").as_bytes()).is_err()
        {
            self.stream = None;
        }
    }

    fn send(&mut self) {
        let (Some(stream), Some(report)) = (self.stream.as_mut(), self.report) else { return };
        if stream.write_all(format!("report={}\n", report.word()).as_bytes()).is_err() {
            self.stream = None;
        } else if report != Report::Busy {
            self.report = None; // said once
        }
    }
}

fn setting(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.into())
}

fn main() {
    // rc.local starts it again: better than going on with one thread less.
    let print = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |panic| {
        print(panic);
        std::process::exit(70);
    }));
    let address = setting("CP_COMPANION_ADDR", MENU);
    let report_script = setting("CP_REPORT_SCRIPT", REPORT_SCRIPT);
    // Read from a file in the tests only.
    let signers = std::env::var("CP_ALLOWED_SIGNERS").ok().and_then(|path| std::fs::read_to_string(path).ok());
    let updates = Updates::new(
        signers.as_deref().unwrap_or(ALLOWED_SIGNERS),
        &std::fs::read_to_string(setting("CP_BUILD_INFO", BUILD_INFO)).unwrap_or_default(),
    );
    let menu = Arc::new(Mutex::new(Link::default()));
    let told = Arc::clone(&menu);
    let companion = Arc::new(Companion {
        web: Web::new(report_script.clone(), updates, move |line| told.lock().unwrap().say(line)),
        report_script,
        menu,
    });
    eprintln!("[companion] waiting for the menu on {address}");
    loop {
        if let Ok(stream) = TcpStream::connect(&address) {
            let end = companion.serve(stream);
            companion.menu.lock().unwrap().stream = None;
            companion.web.close(); // the driver can no longer see that it is open, nor close it
            eprintln!("[companion] menu gone: {end:?}");
        }
        std::thread::sleep(RECONNECT);
    }
}
