//! The Wi-Fi half of wireless Android Auto: carries AAP between the phone and
//! the stock Android Auto receiver, `gal`.
//!
//! The phone connects to `<access point>:5277`. `smartphone_integrator` has to
//! admit it first, under an `aa:` key, which starts `gal` with the USB shim of
//! `aa_wireless/`. That shim replaces the USB pipe with a connection to
//! `127.0.0.1:19822`, and this module copies bytes between the two.
//!
//! Off by default. While it is off nothing listens on either port. A phone that
//! did not go through the Bluetooth handshake first is refused.

use crate::aa_state::{AA_TCP_PORT, AaState};
use crate::si_control::SiGalClient;
use std::io::{self, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Same value as `AA_WIRELESS_PORT_DEFAULT` in `aa_wireless/usb_over_tcp.c`.
pub const AA_GAL_BRIDGE_PORT: u16 = 19822;

/// SI name of every wireless Android Auto phone.
const DEVICE_NAME: &str = "Android Auto";

/// How long a phone already on TCP waits for a busy SI (its last-used-phone
/// grace is 6 s from the first phone it sees), and how often SI is asked again.
const ADMISSION_RETRY_FOR: Duration = Duration::from_secs(10);
const ADMISSION_RETRY_EVERY: Duration = Duration::from_millis(250);

/// How long the bridge waits, once SI admitted the phone, for gal's transport
/// to speak: gal's start, its USB mode-switch check, then its version request.
const GAL_TRANSPORT_WAIT: Duration = Duration::from_secs(12);

/// How long to wait before binding again, e.g. while the access point is down.
const BIND_RETRY: Duration = Duration::from_secs(1);

static SI_LINK_GEN: AtomicU32 = AtomicU32::new(1);

/// Marks the session in the shared state for as long as it exists.
struct SessionFlag<'a>(&'a AaState);

impl<'a> SessionFlag<'a> {
    fn set(state: &'a AaState) -> Self {
        state.set_session_active(true);
        Self(state)
    }
}

impl Drop for SessionFlag<'_> {
    fn drop(&mut self) {
        self.0.set_session_active(false);
    }
}

/// The phone's TCP socket (non-blocking) has not been closed or reset.
fn phone_still_connected(stream: &TcpStream) -> bool {
    let mut probe = [0u8; 1];
    match stream.peek(&mut probe) {
        Ok(0) => false,
        Ok(_) => true,
        Err(e) => matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted),
    }
}


/// An admitted phone. SI drops its device when this goes away.
struct Admission {
    client: SiGalClient,
    epoch: u64,
    link_gen: u32,
    session: u32,
    key: String,
}

impl Admission {
    /// Asks a busy SI again; also returns how many busy answers came first.
    fn request(
        client: &SiGalClient,
        key: &str,
        retry_for: Duration,
        retry_every: Duration,
        keep_trying: impl FnMut() -> bool,
    ) -> io::Result<(Self, u32)> {
        let link_gen = SI_LINK_GEN.fetch_add(1, Ordering::AcqRel).max(1);
        let admitted =
            client.activate(link_gen, key, DEVICE_NAME, retry_for, retry_every, keep_trying)?;
        Ok((
            Self {
                client: client.clone(),
                epoch: admitted.epoch,
                link_gen,
                session: admitted.session,
                key: key.to_string(),
            },
            admitted.busy_retries,
        ))
    }
}

impl Drop for Admission {
    fn drop(&mut self) {
        if let Err(error) =
            self.client
                .remove(self.epoch, self.link_gen, self.session, &self.key, DEVICE_NAME)
        {
            crate::wlog!("[aa-bridge] SI could not remove the phone: {error}");
        }
    }
}

pub struct AaBridge {
    stop: Arc<AtomicBool>,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl AaBridge {
    /// `address` is the access point's own address, so the port is not offered
    /// on any other interface.
    pub fn start(address: &str, client: SiGalClient, state: Arc<AaState>) -> io::Result<Self> {
        Self::start_on(
            format!("{address}:{AA_TCP_PORT}"),
            format!("127.0.0.1:{AA_GAL_BRIDGE_PORT}"),
            client,
            state,
        )
    }

    fn start_on(
        phone_bind: String,
        gal_bind: String,
        client: SiGalClient,
        state: Arc<AaState>,
    ) -> io::Result<Self> {
        let stop = Arc::new(AtomicBool::new(false));
        let stop_bg = Arc::clone(&stop);
        let handle = std::thread::Builder::new()
            .name("aa-bridge".into())
            .spawn(move || {
                let gate = Gate {
                    state: &state,
                    stop: &stop_bg,
                };
                run(&phone_bind, &gal_bind, &client, gate);
            })?;
        Ok(Self {
            stop,
            handle: Some(handle),
        })
    }
}

impl Drop for AaBridge {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

fn listen(address: &str) -> io::Result<TcpListener> {
    let listener = TcpListener::bind(address)?;
    listener.set_nonblocking(true)?;
    Ok(listener)
}

#[derive(Clone, Copy)]
struct Gate<'a> {
    state: &'a AaState,
    stop: &'a AtomicBool,
}

impl Gate<'_> {
    fn stopping(&self) -> bool {
        self.stop.load(Ordering::Acquire)
    }

    fn open(&self) -> bool {
        !self.stopping() && self.state.is_enabled()
    }
}

/// Listens while wireless Android Auto is on, and closes both ports when it is
/// turned off.
fn run(phone_bind: &str, gal_bind: &str, client: &SiGalClient, gate: Gate) {
    let mut bind_failed = false;
    while !gate.stopping() {
        if !gate.open() {
            std::thread::sleep(Duration::from_millis(100));
            continue;
        }
        match listen(phone_bind).and_then(|phone| Ok((phone, listen(gal_bind)?))) {
            Ok((phones, gals)) => {
                bind_failed = false;
                crate::wlog!("[aa-bridge] listening on {phone_bind} and {gal_bind}");
                serve(&phones, &gals, client, gate);
                crate::wlog!("[aa-bridge] stopped listening");
            }
            Err(error) => {
                if !bind_failed {
                    crate::wlog!("[aa-bridge] cannot listen yet: {error}");
                    bind_failed = true;
                }
                let until = Instant::now() + BIND_RETRY;
                while gate.open() && Instant::now() < until {
                    std::thread::sleep(Duration::from_millis(50));
                }
            }
        }
    }
}

fn serve(phones: &TcpListener, gals: &TcpListener, client: &SiGalClient, gate: Gate) {
    while gate.open() {
        match phones.accept() {
            Ok((phone, _)) => serve_phone(phone, gals, client, gate),
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(error) => {
                crate::wlog!("[aa-bridge] phone accept failed: {error}");
                std::thread::sleep(Duration::from_millis(200));
            }
        }
    }
}

fn serve_phone(phone: TcpStream, gals: &TcpListener, client: &SiGalClient, gate: Gate) {
    let Some(key) = gate.state.last_peer() else {
        crate::wlog!("[aa-bridge] phone refused: no Bluetooth handshake came first");
        return;
    };
    // Set before admission: the phone is already here and must not be invited
    // again meanwhile.
    let _session = SessionFlag::set(gate.state);
    // Connections left over from an earlier gal.
    while let Ok((stale, _)) = gals.accept() {
        drop(stale);
    }
    let _ = phone.set_nonblocking(true);
    let admission = Admission::request(
        client,
        &key,
        ADMISSION_RETRY_FOR,
        ADMISSION_RETRY_EVERY,
        || gate.open() && phone_still_connected(&phone),
    );
    let _admission = match admission {
        Ok((admission, busy)) => {
            crate::wlog!("[aa-bridge] SI admitted the phone after {busy} busy answer(s)");
            admission
        }
        Err(error) => {
            crate::wlog!("[aa-bridge] SI refused the phone: {error}");
            gate.state.note_refusal(error.kind());
            return;
        }
    };
    let deadline = Instant::now() + GAL_TRANSPORT_WAIT;
    match await_gal_transport(gals, &phone, deadline, gate) {
        GalTransport::Attached { gal, first, checks } => {
            crate::wlog!("[aa-bridge] gal attached after {checks} USB check connection(s)");
            let summary = relay_streams(&phone, &gal, &first, gate);
            crate::wlog!("[aa-bridge] session ended {summary}");
        }
        GalTransport::PhoneGone { checks } => {
            crate::wlog!("[aa-bridge] phone hung up before gal spoke ({checks} check(s))");
        }
        GalTransport::TimedOut { checks } => {
            crate::wlog!("[aa-bridge] gal did not speak in time ({checks} check(s))");
        }
        GalTransport::Stopped => {}
    }
}

/// How one AAP relay ended: who closed first and how much each side sent.
struct RelaySummary {
    ms: u128,
    reason: String,
    phone_to_gal: u64,
    gal_to_phone: u64,
}

impl std::fmt::Display for RelaySummary {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "after {} ms, {}; phone->gal {} B, gal->phone {} B",
            self.ms, self.reason, self.phone_to_gal, self.gal_to_phone
        )
    }
}

fn relay_is_idle(e: &io::Error) -> bool {
    matches!(
        e.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut | io::ErrorKind::Interrupted
    )
}

/// How the two directions of a relay end together: the first one to stop says why.
struct RelayEnd {
    done: AtomicBool,
    reason: Mutex<Option<String>>,
}

impl RelayEnd {
    fn finish(&self, why: String) {
        if let Ok(mut reason) = self.reason.lock() {
            reason.get_or_insert(why);
        }
        self.done.store(true, Ordering::Release);
    }
}

/// One direction of the relay, until either side closes.
fn pump(
    (from, from_name): (&TcpStream, &str),
    (to, to_name): (&TcpStream, &str),
    counted: &AtomicU64,
    end: &RelayEnd,
    gate: Gate,
) {
    let mut buf = vec![0u8; 65536];
    while !end.done.load(Ordering::Acquire) {
        if !gate.open() {
            end.finish("wireless Android Auto switched off".into());
            break;
        }
        match { from }.read(&mut buf) {
            Ok(0) => end.finish(format!("{from_name} closed")),
            Ok(n) => match { to }.write_all(&buf[..n]) {
                Ok(()) => {
                    counted.fetch_add(n as u64, Ordering::Relaxed);
                }
                Err(e) => end.finish(format!("{to_name} write failed: {e}")),
            },
            Err(e) if relay_is_idle(&e) => {}
            Err(e) => end.finish(format!("{from_name} read failed: {e}")),
        }
    }
    let _ = from.shutdown(std::net::Shutdown::Both);
    let _ = to.shutdown(std::net::Shutdown::Both);
}

/// Relay AAP both ways until either side closes. `gal_first` is what gal's transport sent
/// before the relay started (its version request); it goes to the phone first.
///
/// Both directions use the same two sockets. `try_clone()` would `dup()` them, and on
/// QNX 6.5 `send()` on a duplicated socket returns ENOSYS (see hook/framework/bus.c).
fn relay_streams(
    phone: &TcpStream,
    gal: &TcpStream,
    gal_first: &[u8],
    gate: Gate,
) -> RelaySummary {
    let started = Instant::now();
    for socket in [phone, gal] {
        let _ = socket.set_nonblocking(false);
        let _ = socket.set_nodelay(true);
        let _ = socket.set_read_timeout(Some(Duration::from_millis(250)));
        let _ = socket.set_write_timeout(Some(Duration::from_secs(5)));
    }
    let end = RelayEnd {
        done: AtomicBool::new(false),
        reason: Mutex::new(None),
    };
    let phone_to_gal = AtomicU64::new(0);
    let gal_to_phone = AtomicU64::new(0);
    match { phone }.write_all(gal_first) {
        Ok(()) => {
            gal_to_phone.store(gal_first.len() as u64, Ordering::Relaxed);
        }
        Err(e) => end.finish(format!("phone write failed: {e}")),
    }
    std::thread::scope(|scope| {
        let upstream = std::thread::Builder::new()
            .name("aa-relay-rx".into())
            .spawn_scoped(scope, || {
                pump((phone, "phone"), (gal, "gal"), &phone_to_gal, &end, gate)
            });
        if let Err(e) = upstream {
            end.finish(format!("relay thread failed: {e}"));
        }
        pump((gal, "gal"), (phone, "phone"), &gal_to_phone, &end, gate);
    });
    RelaySummary {
        ms: started.elapsed().as_millis(),
        reason: end
            .reason
            .into_inner()
            .ok()
            .flatten()
            .unwrap_or_else(|| "ended".into()),
        phone_to_gal: phone_to_gal.into_inner(),
        gal_to_phone: gal_to_phone.into_inner(),
    }
}

/// What the bridge found while waiting for gal's AAP transport.
enum GalTransport {
    /// gal's transport connection, with the first bytes it sent.
    Attached { gal: TcpStream, first: Vec<u8>, checks: u32 },
    PhoneGone { checks: u32 },
    TimedOut { checks: u32 },
    Stopped,
}

/// Accept gal's connections until one speaks. Stock gal opens a USB connection per job,
/// and the shim (aa_wireless/usb_over_tcp.c) makes each one a connection here: first
/// UsbdiDeviceManager's mode-switch check (attach, sees the device already in AOA mode,
/// disconnect; no transfer), then UsbdiTransport's data connection, which starts AAP with
/// the head unit's version request. Relaying the check would end the session at once, so a
/// connection that closes without a byte is skipped while the phone waits.
fn await_gal_transport(
    gal_listener: &TcpListener,
    phone: &TcpStream,
    deadline: Instant,
    gate: Gate,
) -> GalTransport {
    let _ = phone.set_nonblocking(true);
    let mut checks = 0u32;
    let mut buf = vec![0u8; 65536];
    loop {
        if !gate.open() {
            return GalTransport::Stopped;
        }
        if Instant::now() >= deadline {
            return GalTransport::TimedOut { checks };
        }
        if !phone_still_connected(phone) {
            return GalTransport::PhoneGone { checks };
        }
        let gal = match gal_listener.accept() {
            Ok((gal, _)) => gal,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(25));
                continue;
            }
            Err(e) => {
                crate::wlog!("[aa-bridge] gal bridge accept failed: {e}");
                std::thread::sleep(Duration::from_millis(100));
                continue;
            }
        };
        let _ = gal.set_nonblocking(false);
        let _ = gal.set_read_timeout(Some(Duration::from_millis(100)));
        let opened = Instant::now();
        loop {
            if !gate.open() {
                return GalTransport::Stopped;
            }
            if Instant::now() >= deadline {
                return GalTransport::TimedOut { checks };
            }
            match (&gal).read(&mut buf) {
                Ok(0) => {
                    checks += 1;
                    crate::wlog!(
                        "[aa-bridge] gal closed bridge connection #{checks} after {} ms without data (USB mode-switch check); waiting for its transport",
                        opened.elapsed().as_millis()
                    );
                    break;
                }
                Ok(n) => {
                    return GalTransport::Attached { gal, first: buf[..n].to_vec(), checks };
                }
                Err(e) if relay_is_idle(&e) => {
                    if !phone_still_connected(phone) {
                        return GalTransport::PhoneGone { checks };
                    }
                }
                Err(e) => {
                    checks += 1;
                    crate::wlog!(
                        "[aa-bridge] gal bridge connection #{checks} failed before data: {e}; waiting for its transport"
                    );
                    break;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixListener;
    use std::path::PathBuf;

    const KEY: &str = "aa:02:00:00:AA:00:01";
    const HELLO: u8 = 1;
    const UPSERT: u8 = 3;
    const ACTIVATE: u8 = 4;
    const REMOVE: u8 = 6;
    const GAL: u8 = 0x10;

    #[derive(Debug, Clone, Copy, PartialEq)]
    struct Request {
        op: u8,
        flags: u8,
        id: u32,
        daemon: u32,
        session: u32,
    }

    /// A smartphone_integrator that answers with `reply(request) -> (result, session,
    /// wired)` and stops after an accepted REMOVE, or once `requests` were served.
    struct FakeSi {
        path: PathBuf,
        seen: Arc<Mutex<Vec<Request>>>,
        thread: std::thread::JoinHandle<()>,
    }

    impl FakeSi {
        fn start(
            tag: &str,
            requests: usize,
            mut reply: impl FnMut(&Request) -> (u32, u32, bool) + Send + 'static,
        ) -> Self {
            let path = std::env::temp_dir().join(format!("aa_{tag}_{}.sock", std::process::id()));
            let _ = std::fs::remove_file(&path);
            let listener = UnixListener::bind(&path).unwrap();
            let seen = Arc::new(Mutex::new(Vec::new()));
            let log = Arc::clone(&seen);
            let thread = std::thread::spawn(move || {
                for _ in 0..requests {
                    let (mut stream, _) = listener.accept().unwrap();
                    let mut raw = [0u8; 192];
                    stream.read_exact(&mut raw).unwrap();
                    let word = |at: usize| u32::from_le_bytes(raw[at..at + 4].try_into().unwrap());
                    let request = Request {
                        op: raw[5],
                        flags: raw[6],
                        id: word(12),
                        daemon: word(24),
                        session: word(160),
                    };
                    log.lock().unwrap().push(request);
                    let (result, session, wired) = reply(&request);
                    let mut out = [0u8; 192];
                    out[0..4].copy_from_slice(b"SIR2");
                    out[4] = 2;
                    out[5] = request.op;
                    for (at, value) in [
                        (8, 192),
                        (12, request.id),
                        (16, 0x55667788),
                        (20, 0x11223344),
                        (32, result),
                        (36, 101),
                        (40, session),
                        (60, u32::from(wired) << 1),
                    ] {
                        out[at..at + 4].copy_from_slice(&u32::to_le_bytes(value));
                    }
                    stream.write_all(&out).unwrap();
                    if request.op == REMOVE && result == 0 {
                        break;
                    }
                }
            });
            Self { path, seen, thread }
        }

        /// The CarPlay side's client: Android Auto has to share its epoch and
        /// request numbers.
        fn client(&self) -> SiGalClient {
            crate::si_control::SiReceiverControl::new(&self.path, 5000)
                .unwrap()
                .gal_client()
        }

        fn finish(self) -> Vec<Request> {
            self.thread.join().unwrap();
            let _ = std::fs::remove_file(&self.path);
            let seen = self.seen.lock().unwrap().clone();
            for pair in seen.windows(2) {
                assert_eq!(pair[0].daemon, pair[1].daemon, "one daemon epoch");
                assert!(pair[0].id < pair[1].id, "request numbers must grow");
            }
            seen
        }
    }

    fn busy_on(op: u8, mut times: u32) -> impl FnMut(&Request) -> (u32, u32, bool) + Send {
        move |request| {
            if request.op == op && times > 0 {
                times -= 1;
                (3, 0, false)
            } else {
                (0, 7, false)
            }
        }
    }

    fn ops(seen: &[Request]) -> Vec<u8> {
        seen.iter().map(|request| request.op).collect()
    }

    fn admit(
        client: &SiGalClient,
        retry_ms: u64,
        keep_trying: impl FnMut() -> bool,
    ) -> io::Result<(Admission, u32)> {
        Admission::request(
            client,
            KEY,
            Duration::from_millis(retry_ms),
            Duration::from_millis(10),
            keep_trying,
        )
    }

    #[test]
    fn admission_is_tagged_and_removed_on_drop() {
        let si = FakeSi::start("tagged", 4, busy_on(0, 0));
        drop(admit(&si.client(), 0, || false).unwrap());
        let seen = si.finish();
        assert_eq!(ops(&seen), [HELLO, UPSERT, ACTIVATE, REMOVE]);
        assert!(seen[1..].iter().all(|request| request.flags == GAL));
        assert_eq!(seen[3].session, 7);
    }

    #[test]
    fn admission_waits_for_a_busy_si() {
        // Busy on ACTIVATE: the last-used phone's grace. Busy on UPSERT: the
        // previous gal is still exiting.
        for (op, expected) in [
            (ACTIVATE, [HELLO, UPSERT, ACTIVATE, ACTIVATE, ACTIVATE, REMOVE]),
            (UPSERT, [HELLO, UPSERT, UPSERT, UPSERT, ACTIVATE, REMOVE]),
        ] {
            let si = FakeSi::start(&format!("busy{op}"), 64, busy_on(op, 2));
            let mut asked = 0;
            let (admission, busy) = admit(&si.client(), 5_000, || {
                asked += 1;
                true
            })
            .unwrap();
            drop(admission);
            assert_eq!((asked, busy), (2, 2));
            assert_eq!(ops(&si.finish()), expected);
        }
    }

    #[test]
    fn refused_phone_leaves_no_device_in_si() {
        // Never admitted in time: the HMI would offer an idle device as a new one.
        let si = FakeSi::start("refused", 64, busy_on(ACTIVATE, u32::MAX));
        let error = admit(&si.client(), 45, || true).err().unwrap();
        assert_eq!(error.kind(), io::ErrorKind::WouldBlock);
        let seen = ops(&si.finish());
        assert_eq!(seen.last(), Some(&REMOVE));
        assert!((2..=5).contains(&seen.iter().filter(|&&op| op == ACTIVATE).count()));

        // The phone hung up while waiting.
        let si = FakeSi::start("gone", 64, busy_on(ACTIVATE, u32::MAX));
        let mut checks = 0;
        assert!(
            admit(&si.client(), 10_000, || {
                checks += 1;
                checks < 2
            })
            .is_err()
        );
        assert_eq!(ops(&si.finish()), [HELLO, UPSERT, ACTIVATE, ACTIVATE, REMOVE]);
    }

    #[test]
    fn phone_that_si_never_took_is_not_removed() {
        // UPSERT stays busy because another session owns this phone: removing
        // it would end that session.
        let si = FakeSi::start("upsert", 3, busy_on(UPSERT, u32::MAX));
        let mut checks = 0;
        assert!(
            admit(&si.client(), 5_000, || {
                checks += 1;
                checks < 2
            })
            .is_err()
        );
        assert_eq!(ops(&si.finish()), [HELLO, UPSERT, UPSERT]);
    }

    #[test]
    fn wired_session_wins_at_once() {
        let si = FakeSi::start("wired", 1, |_| (0, 0, true));
        let error = admit(&si.client(), 5_000, || true).err().unwrap();
        assert_eq!(error.kind(), io::ErrorKind::WouldBlock);
        assert_eq!(ops(&si.finish()), [HELLO]);
    }

    #[test]
    fn stale_removal_is_repeated_with_the_current_session() {
        // ACTIVATE moved SI's session on before it failed.
        let mut removals = 0;
        let si = FakeSi::start("stale", 64, move |request| match request.op {
            ACTIVATE => (7, 0, false),
            REMOVE => {
                removals += 1;
                if removals == 1 { (2, 0, false) } else { (0, 9, false) }
            }
            2 => (0, 9, false),
            _ => (0, 0, false),
        });
        let error = admit(&si.client(), 0, || true).err().unwrap();
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
        let seen = si.finish();
        assert_eq!(ops(&seen), [HELLO, UPSERT, ACTIVATE, REMOVE, 2, REMOVE]);
        assert_eq!(seen[5].session, 9);
    }

    fn free_address() -> String {
        TcpListener::bind("127.0.0.1:0")
            .and_then(|listener| listener.local_addr())
            .unwrap()
            .to_string()
    }

    fn connect(address: &str) -> TcpStream {
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            match TcpStream::connect(address) {
                Ok(stream) => return stream,
                Err(error) if Instant::now() >= deadline => panic!("{address}: {error}"),
                Err(_) => std::thread::sleep(Duration::from_millis(10)),
            }
        }
    }

    fn wait_until(mut ready: impl FnMut() -> bool) {
        let deadline = Instant::now() + Duration::from_secs(5);
        while !ready() {
            assert!(Instant::now() < deadline, "timed out");
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    fn expect(stream: &mut TcpStream, wanted: &[u8]) {
        let mut got = vec![0u8; wanted.len()];
        stream.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        stream.read_exact(&mut got).unwrap();
        assert_eq!(got, wanted);
    }

    #[test]
    fn relays_a_phone_past_the_usb_check() {
        let state = Arc::new(AaState::default());
        state.set_enabled(true);
        let (phone_address, gal_address) = (free_address(), free_address());
        let si = FakeSi::start("relay", 64, busy_on(0, 0));
        let bridge = AaBridge::start_on(
            phone_address.clone(),
            gal_address.clone(),
            si.client(),
            Arc::clone(&state),
        )
        .unwrap();

        // No Bluetooth handshake yet: hung up on, and SI hears nothing.
        let mut stranger = connect(&phone_address);
        assert_eq!(stranger.read(&mut [0u8; 1]).unwrap(), 0);
        assert!(si.seen.lock().unwrap().is_empty());

        state.set_last_peer(Some(KEY.into()));
        let mut phone = connect(&phone_address);
        phone.write_all(b"EARLY").unwrap(); // held until gal's transport speaks
        // SI starts gal when it admits the phone, not before.
        wait_until(|| si.seen.lock().unwrap().len() == 3);
        assert!(state.is_session_active());
        drop(connect(&gal_address)); // the mode-switch check
        let mut gal = connect(&gal_address);
        gal.write_all(b"VERSION-REQUEST").unwrap();
        expect(&mut phone, b"VERSION-REQUEST");
        expect(&mut gal, b"EARLY");
        let big: Vec<u8> = (0..300_000u32).map(|i| i as u8).collect();
        let sent = big.clone();
        let writer = std::thread::spawn(move || {
            phone.write_all(&sent).unwrap();
            phone
        });
        expect(&mut gal, &big);
        let mut phone = writer.join().unwrap();
        gal.write_all(b"VIDEO-FOCUS").unwrap();
        expect(&mut phone, b"VIDEO-FOCUS");

        drop(gal);
        assert_eq!(phone.read(&mut [0u8; 1]).unwrap(), 0, "both sides end together");
        assert_eq!(ops(&si.finish()), [HELLO, UPSERT, ACTIVATE, REMOVE]);
        wait_until(|| !state.is_session_active());
        drop(bridge);
    }

    #[test]
    fn nothing_listens_while_switched_off() {
        let state = Arc::new(AaState::default());
        state.set_last_peer(Some(KEY.into()));
        let (phone_address, gal_address) = (free_address(), free_address());
        let si = FakeSi::start("off", 64, busy_on(0, 0));
        let bridge = AaBridge::start_on(
            phone_address.clone(),
            gal_address.clone(),
            si.client(),
            Arc::clone(&state),
        )
        .unwrap();
        std::thread::sleep(Duration::from_millis(250));
        assert!(TcpStream::connect(&phone_address).is_err());
        assert!(TcpStream::connect(&gal_address).is_err());

        state.set_enabled(true);
        let mut phone = connect(&phone_address);
        wait_until(|| si.seen.lock().unwrap().len() == 3);
        let mut gal = connect(&gal_address);
        gal.write_all(b"HELLO").unwrap();
        expect(&mut phone, b"HELLO");

        // Switching off ends the session and closes both ports.
        state.set_enabled(false);
        assert_eq!(phone.read(&mut [0u8; 1]).unwrap(), 0);
        assert_eq!(ops(&si.finish()), [HELLO, UPSERT, ACTIVATE, REMOVE]);
        wait_until(|| TcpStream::connect(&phone_address).is_err());
        drop(bridge);
    }

    #[test]
    fn waiting_for_gal_ends_when_the_phone_leaves_or_time_is_up() {
        let state = AaState::default();
        state.set_enabled(true);
        let stop = AtomicBool::new(false);
        let gate = Gate {
            state: &state,
            stop: &stop,
        };
        let gals = listen("127.0.0.1:0").unwrap();
        let phones = TcpListener::bind("127.0.0.1:0").unwrap();
        let remote = TcpStream::connect(phones.local_addr().unwrap()).unwrap();
        let (phone, _) = phones.accept().unwrap();
        let soon = Instant::now() + Duration::from_millis(300);
        assert!(matches!(
            await_gal_transport(&gals, &phone, soon, gate),
            GalTransport::TimedOut { checks: 0 }
        ));
        drop(remote);
        let later = Instant::now() + Duration::from_secs(5);
        assert!(matches!(
            await_gal_transport(&gals, &phone, later, gate),
            GalTransport::PhoneGone { .. }
        ));
    }
}
