//! The page for the phone, asked the way a browser does, with a script in place of the logs.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command};
use std::time::Duration;

struct Car {
    process: Child,
    menu: BufReader<TcpStream>,
    folder: PathBuf,
    address: String,
}

impl Car {
    fn start(name: &str, page: &str) -> Self {
        let folder = std::env::temp_dir().join(format!("companion-page-{}-{name}", std::process::id()));
        std::fs::create_dir_all(folder.join("001/tmp")).unwrap();
        let script = folder.join("report.sh");
        std::fs::write(
            &script,
            "[ \"$1\" = phone ] || exit 1\nd=${0%/*}\n[ ! -e \"$d/broken\" ] || exit 1\n\
             echo hello > \"$d/001/info.txt\"; echo log > \"$d/001/tmp/a.log\"; sleep 0.3\n\
             echo \"folder=$d/001\"; echo \"file=$d/001/info.txt\"; echo \"file=$d/001/tmp/a.log\"\n\
             echo \"file=$d/001/gone\"; echo \"file=$d/report.sh.other\"; echo result=saved\n",
        )
        .unwrap();
        std::fs::write(folder.join("report.sh.other"), "outside").unwrap();
        let menu = TcpListener::bind("127.0.0.1:0").unwrap();
        let process = Command::new(env!("CARGO_BIN_EXE_carplay-companion"))
            .env("CP_COMPANION_ADDR", menu.local_addr().unwrap().to_string())
            .env("CP_REPORT_SCRIPT", &script)
            .env("CP_PAGE_ADDR", page)
            .env("CP_ALLOWED_SIGNERS", signed("allowed_signers"))
            .env("CP_BUILD_INFO", folder.join("carplay_build.txt"))
            .env("CP_UPDATE_CARDS", format!("{0}/none {0}/maps {0}/card", folder.display()))
            .spawn()
            .unwrap();
        let (menu, _) = menu.accept().unwrap();
        menu.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
        Self { process, menu: BufReader::new(menu), folder, address: String::new() }
    }

    fn press(&mut self, word: &str) {
        self.menu.get_mut().write_all(format!("{word}\n").as_bytes()).unwrap();
    }

    fn said(&mut self) -> String {
        let mut line = String::new();
        self.menu.read_line(&mut line).unwrap();
        line.trim_end().to_owned()
    }

    /// Opens the page and returns its code.
    fn open(&mut self) -> String {
        self.press("open");
        let said = self.said();
        let mut words = said.split(' ');
        assert_eq!(words.next(), Some("page=open"), "{said}");
        self.address = words.next().unwrap().to_owned();
        words.next().unwrap().to_owned()
    }

    fn raw(&self, request: &str) -> (u16, Vec<u8>) {
        raw(&self.address, request.as_bytes())
    }

    fn ask(&self, method: &str, path: &str, session: &str, body: &str) -> (u16, String) {
        request(&self.address, method, path, session, body)
    }

    fn bytes(&self, method: &str, path: &str, session: &str, body: &str) -> (u16, Vec<u8>) {
        self.raw(&head(&self.address, method, path, session, body))
    }

    fn report(&self, session: &str) -> String {
        for _ in 0..100 {
            let (status, text) = self.ask("GET", "/api/status", session, "");
            assert_eq!(status, 200);
            let report = text.lines().next().unwrap();
            if report != "report=busy" {
                return report.to_owned();
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        panic!("the report does not end");
    }
}

/// A small package signed by ssh-keygen, with its signature.
fn signed(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/signed").join(name)
}

const BUILD_INFO: &str = "built_at=2026-06-01 14:00 (2026-06-01T12:00:00Z)\nstamp=2026-06-01_1400\ncommit=abc1234\n";

/// Its files, in the order of its manifest.
fn package() -> [(&'static str, Vec<u8>); 4] {
    [
        ("carplay/build_info.txt", BUILD_INFO.into()),
        ("carplay/root/hooks/a.so", (0..=255).cycle().take(256 * 1200).collect()),
        ("command.sh", Vec::new()),
        ("custom.sh", b"echo hello\n".to_vec()),
    ]
}

fn manifest() -> String {
    let text = |name| std::fs::read_to_string(signed(name)).unwrap();
    format!("{}\0{}\0{BUILD_INFO}", text("manifest.sha256"), text("manifest.sha256.sig"))
}

fn raw(address: &str, request: &[u8]) -> (u16, Vec<u8>) {
    let mut stream = TcpStream::connect(address).unwrap();
    stream.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
    stream.write_all(request).unwrap();
    let mut answer = Vec::new();
    stream.read_to_end(&mut answer).unwrap();
    let end = answer.windows(4).position(|four| four == b"\r\n\r\n").unwrap();
    let head = String::from_utf8(answer[..end].to_vec()).unwrap();
    (head[9..12].parse().unwrap(), answer[end + 4..].to_vec())
}

fn head(address: &str, method: &str, path: &str, session: &str, body: &str) -> String {
    format!(
        "{method} {path} HTTP/1.1\r\nHost: {address}\r\nX-Session: {session}\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    )
}

fn request(address: &str, method: &str, path: &str, session: &str, body: &str) -> (u16, String) {
    let (status, body) = raw(address, head(address, method, path, session, body).as_bytes());
    (status, String::from_utf8(body).unwrap())
}

impl Drop for Car {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
        let _ = std::fs::remove_dir_all(&self.folder);
    }
}

#[test]
fn a_phone_with_the_code_downloads_a_report() {
    let mut car = Car::start("report", "127.0.0.1:0");
    let code = car.open();
    let (status, session) = car.ask("POST", "/api/login", "", &code);
    assert_eq!((status, session.len()), (200, 32));
    assert_eq!(car.ask("GET", "/api/report.zip", &session, "").0, 404);
    assert_eq!(car.ask("POST", "/api/report", &session, "").0, 202);
    assert_eq!(car.ask("POST", "/api/report", &session, "").0, 409);
    assert_eq!(car.report(&session), "report=ready");
    let (status, zip) = car.bytes("GET", "/api/report.zip", &session, "");
    assert_eq!(status, 200);
    let text = String::from_utf8_lossy(&zip);
    assert!(text.contains("carplay_report/info.txt") && text.contains("carplay_report/tmp/a.log"));
    assert!(!text.contains("other") && !text.contains("gone"));
    assert!(!car.folder.join("001/info.txt").exists(), "the copy stays on the unit");

    std::fs::write(car.folder.join("broken"), "").unwrap();
    assert_eq!(car.ask("POST", "/api/report", &session, "").0, 202);
    assert_eq!(car.report(&session), "report=failed");

    // Opening again changes nothing, closing ends the session and frees the address.
    assert_eq!(car.open(), code);
    assert_eq!(car.ask("POST", "/api/close", &session, "").0, 200);
    assert_eq!(car.said(), "page=closed");
    assert!(TcpStream::connect(&car.address).is_err());
    let next = car.open();
    assert_ne!((&next, car.ask("GET", "/api/status", &session, "").0), (&code, 200));
    car.press("close");
    assert_eq!(car.said(), "page=closed");
}

#[test]
fn the_menu_shows_and_changes_its_settings() {
    let mut car = Car::start("settings", "127.0.0.1:0");
    let code = car.open();
    let (_, session) = car.ask("POST", "/api/login", "", &code);
    let answer = |car: &mut Car, question: &str, rows: &str| {
        assert_eq!(car.said(), question);
        car.menu.get_mut().write_all(format!("{rows}rows=end\n").as_bytes()).unwrap();
    };
    std::thread::scope(|scope| {
        let (address, session) = (car.address.clone(), session.clone());
        let phone = scope.spawn(move || {
            let ask = |method: &str, body: &str| request(&address, method, "/api/settings", &session, body);
            [ask("GET", ""), ask("POST", "7=2"), ask("POST", "7=2\nreport"), ask("GET", "")]
        });
        answer(&mut car, "settings", "row=section\t\u{c9}cran\nrow=7\t1\t0\tA\t\tB\tC\tD\n");
        answer(&mut car, "set 7 2", "row=7\t1\t2\tA\t\tB\tC\tD\n");
        answer(&mut car, "settings", "");
        let [all, changed, refused, none] = phone.join().unwrap();
        assert_eq!(all, (200, "section\t\u{c9}cran\n7\t1\t0\tA\t\tB\tC\tD\n".into()));
        assert_eq!(changed, (200, "7\t1\t2\tA\t\tB\tC\tD\n".into()));
        assert_eq!(refused.0, 400);
        assert_eq!(none, (200, String::new()));
    });
    assert_eq!(car.ask("GET", "/api/settings", &session, "").0, 504);
}

#[test]
fn nothing_without_the_code() {
    let mut car = Car::start("refused", "127.0.0.1:0");
    let code = car.open();
    let host = car.address.clone();
    let (status, page) = car.raw(&format!("GET / HTTP/1.1\r\nHost: {host}\r\n\r\n"));
    assert!(status == 200 && !String::from_utf8(page).unwrap().contains(&code));
    // Another site: a name that points here, or a form, which cannot add our header.
    assert_eq!(car.raw("GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n").0, 421);
    let form = format!("POST /api/login HTTP/1.1\r\nHost: {host}\r\nContent-Length: 6\r\n\r\n{code}");
    assert_eq!(car.raw(&form).0, 403);
    for (method, path) in [("GET", "/api/status"), ("GET", "/api/settings"), ("POST", "/api/settings"), ("POST", "/api/report"), ("GET", "/api/report.zip"), ("POST", "/api/close"), ("GET", "/etc/passwd")] {
        for session in ["", "0123456789abcdef0123456789abcdef"] {
            assert_eq!(car.ask(method, path, session, "").0, 403, "{method} {path}");
        }
    }
    // Five wrong codes close it.
    let wrong = if code == "000000" { "000001" } else { "000000" };
    for left in (0..5).rev() {
        assert_eq!(car.ask("POST", "/api/login", "", wrong), (403, format!("tries={left}")));
    }
    assert_eq!(car.said(), "page=closed");
}

#[test]
fn it_needs_the_hotspot_and_the_menu() {
    let mut car = Car::start("hotspot", "192.0.2.1:8080");
    car.press("open");
    assert_eq!(car.said(), "page=no_hotspot");
    drop(car);

    let mut car = Car::start("menu", "127.0.0.1:0");
    car.open();
    car.menu.get_ref().shutdown(std::net::Shutdown::Both).unwrap();
    for _ in 0..100 {
        if TcpStream::connect(&car.address).is_err() {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    panic!("still open without the menu");
}

impl Car {
    fn session(&mut self) -> String {
        let code = self.open();
        self.ask("POST", "/api/login", "", &code).1
    }

    fn send(&self, session: &str, index: usize, content: &[u8]) -> (u16, String) {
        let mut request = format!(
            "POST /api/update/{index} HTTP/1.1\r\nHost: {}\r\nX-Session: {session}\r\nContent-Length: {}\r\n\r\n",
            self.address,
            content.len()
        )
        .into_bytes();
        request.extend(content);
        let (status, body) = raw(&self.address, &request);
        (status, String::from_utf8(body).unwrap())
    }

    fn card(&self) -> PathBuf {
        let card = self.folder.join("card");
        for folder in ["maps/navDatabase", "maps/apps", "maps/esd", "card/apps", "card/esd"] {
            std::fs::create_dir_all(self.folder.join(folder)).unwrap();
        }
        card
    }
}

fn no(word: &str) -> (u16, String) {
    (409, word.into())
}

fn ok() -> (u16, String) {
    (200, "ok".into())
}

#[test]
fn a_signed_package_replaces_the_one_on_the_card() {
    let mut car = Car::start("update", "127.0.0.1:0");
    let session = car.session();
    assert_eq!(car.ask("GET", "/api/status", &session, "").1, "report=none\nupdate=unknown\n");
    assert_eq!(car.ask("POST", "/api/update", &session, &manifest()), no("no_card"));
    let card = car.card();
    let write = |name: &str, text: &str| {
        let path = card.join(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text).unwrap();
    };
    write("mod/custom.sh", "something else");
    write("mod/mfi/identity.pk8", "the driver's");
    write("mod.new/left", "by an upload that was cut");

    for (previous, kept) in [("something else", "mod.old/custom.sh"), ("echo hello\n", "mod.old2/custom.sh")] {
        assert_eq!(std::fs::read_to_string(card.join("mod/custom.sh")).unwrap(), previous);
        assert_eq!(car.ask("POST", "/api/update", &session, &manifest()), ok());
        assert!(!card.join("mod.new/left").exists());
        for (index, (_, content)) in package().iter().enumerate() {
            assert_eq!(car.ask("POST", "/api/update/ready", &session, ""), no("package"));
            assert_eq!(car.send(&session, index, content), ok());
        }
        assert_eq!(car.ask("POST", "/api/update/ready", &session, ""), ok());
        for (name, content) in package() {
            assert_eq!(std::fs::read(card.join("mod").join(name)).unwrap(), content, "{name}");
        }
        for name in ["manifest.sha256", "manifest.sha256.sig"] {
            let sent = std::fs::read(card.join("mod/carplay").join(name)).unwrap();
            assert_eq!(sent, std::fs::read(signed(name)).unwrap());
        }
        assert_eq!(std::fs::read_to_string(card.join("mod/mfi/identity.pk8")).unwrap(), "the driver's");
        assert_eq!(std::fs::read_to_string(card.join(kept)).unwrap(), previous);
        assert!(!card.join("mod.new").exists());
    }
    // A third one takes the place of our own older package, never of what the driver had there.
    assert_eq!(car.ask("POST", "/api/update", &session, &manifest()), ok());
    for (index, (_, content)) in package().iter().enumerate() {
        assert_eq!(car.send(&session, index, content), ok());
    }
    assert_eq!(car.ask("POST", "/api/update/ready", &session, ""), ok());
    assert_eq!(std::fs::read_to_string(card.join("mod.old/custom.sh")).unwrap(), "something else");
    assert!(card.join("mod.old2").exists() && !card.join("mod.old3").exists());
    assert_eq!(car.ask("POST", "/api/update/ready", &session, ""), no("package"));
}

#[test]
fn only_the_files_that_were_signed_are_taken() {
    let mut car = Car::start("refused", "127.0.0.1:0");
    let card = car.card();
    let session = car.session();
    let start = |text: &str| car.ask("POST", "/api/update", &session, text);
    assert_eq!(car.send(&session, 0, BUILD_INFO.as_bytes()), no("package"));
    assert_eq!(start("nothing"), no("package"));
    assert_eq!(start(&manifest().replacen("custom.sh", "custom.s2", 1)), no("signature"));
    assert_eq!(start(&manifest().replace("commit=abc1234", "commit=abc1235")), no("package"));
    assert!(!card.join("mod.new").exists());

    assert_eq!(start(&manifest()), ok());
    assert_eq!(car.send(&session, 3, b"echo hullo\n"), no("package"));
    assert!(!card.join("mod.new/custom.sh").exists());
    assert_eq!(car.send(&session, 4, b"more"), no("package"));
    let word = car.ask("POST", "/api/update/../../x", &session, "");
    assert_eq!(word, no("package"));
    assert_eq!(car.send("", 3, b"echo hello\n").0, 403);
    // A file that cannot be written, sent whole all the same.
    std::fs::write(card.join("mod.new/carplay"), "").unwrap();
    assert_eq!(car.send(&session, 1, &package()[1].1), no("card"));
    assert!(!card.join("mod").exists());
}

#[test]
fn an_older_version_is_refused() {
    for (installed, answer) in [
        ("built_at=x (2026-06-01T12:00:01Z)\n", no("older")),
        ("built_at=x (2026-06-01T12:00:00Z)\n", ok()),
        ("built_at=x (2026-05-31T23:00:00Z)\n", ok()),
    ] {
        let name = format!("older-{}", installed[12..31].replace(':', ""));
        let folder = std::env::temp_dir().join(format!("companion-page-{}-{name}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        std::fs::write(folder.join("carplay_build.txt"), installed).unwrap();
        let mut car = Car::start(&name, "127.0.0.1:0");
        car.card();
        let session = car.session();
        assert_eq!(car.ask("POST", "/api/update", &session, &manifest()), answer, "{installed}");
    }
}
