//! The Bluetooth half of wireless Android Auto.
//!
//! Over its own RFCOMM service the head unit invites the phone, hands it the
//! access point's name and key, and names the TCP port of `aa_bridge`. The
//! messages are protobufs behind a four-byte header: big-endian length, then
//! big-endian type.
//!
//! The `btstack` graft carries one RFCOMM link at a time, shared with CarPlay,
//! so an idle Android Auto link has to give the slot back.

use crate::aa_state::{AA_TCP_PORT, AaState};
use crate::control::Config;
use crate::{
    BridgeFrame, MAX_DATA, TYPE_CONNECT_REQUEST, TYPE_CONNECTED, TYPE_DATA, TYPE_DISCONNECTED,
};
use std::path::PathBuf;
use std::sync::Arc;

const WIFI_START_REQUEST: u16 = 1;
const WIFI_INFO_REQUEST: u16 = 2;
const WIFI_INFO_RESPONSE: u16 = 3;
const WIFI_VERSION_REQUEST: u16 = 4;
const WIFI_VERSION_RESPONSE: u16 = 5;
const WIFI_CONNECT_STATUS: u16 = 6;
const WIFI_START_RESPONSE: u16 = 7;

const SECURITY_WPA2_PERSONAL: u64 = 8;
const AP_TYPE_STATIC: u64 = 0;

const MAX_PAYLOAD: usize = 4096;

/// No automatic invitation for this long after SI refused the phone. Without
/// it the phone comes back at once, and the loop starves a wired session.
const BUSY_COOLDOWN_MS: u64 = 15_000;
const DENIED_COOLDOWN_MS: u64 = 30_000;
/// A tap on the phone in the menu invites it again, but not in a burst.
const MANUAL_INTERVAL_MS: u64 = 10_000;
/// A link that Bluetooth restored during a session is good for one more
/// invitation if the session then ends within this time.
const RECONNECT_WINDOW_MS: u64 = 10_000;
/// How long the graft keeps trying to reach a phone.
const CALL_MS: u64 = 12_000;
/// An idle link gives the shared RFCOMM slot back after this long.
const IDLE_RELEASE_MS: u64 = 15_000;

/* ---- protobuf --------------------------------------------------------------- */

fn put_varint(out: &mut Vec<u8>, mut value: u64) {
    while value >= 0x80 {
        out.push(value as u8 | 0x80);
        value >>= 7;
    }
    out.push(value as u8);
}

fn put_uint(out: &mut Vec<u8>, field: u8, value: u64) {
    out.push(field << 3);
    put_varint(out, value);
}

fn put_string(out: &mut Vec<u8>, field: u8, value: &str) {
    out.push(field << 3 | 2);
    put_varint(out, value.len() as u64);
    out.extend_from_slice(value.as_bytes());
}

fn take_varint(data: &mut &[u8]) -> Option<u64> {
    let mut value = 0u64;
    for shift in (0..64).step_by(7) {
        let (&byte, rest) = data.split_first()?;
        *data = rest;
        value |= u64::from(byte & 0x7f) << shift;
        if byte & 0x80 == 0 {
            return Some(value);
        }
    }
    None
}

/// The first varint stored under `wanted`; None if absent or malformed.
fn read_uint(mut data: &[u8], wanted: u64) -> Option<u64> {
    while !data.is_empty() {
        let tag = take_varint(&mut data)?;
        let skip = match tag & 7 {
            0 => {
                let value = take_varint(&mut data)?;
                if tag >> 3 == wanted {
                    return Some(value);
                }
                0
            }
            1 => 8,
            2 => usize::try_from(take_varint(&mut data)?).ok()?,
            5 => 4,
            _ => return None,
        };
        data = data.get(skip..)?;
    }
    None
}

fn message(kind: u16, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(4 + payload.len());
    out.extend_from_slice(&(payload.len() as u16).to_be_bytes());
    out.extend_from_slice(&kind.to_be_bytes());
    out.extend_from_slice(payload);
    out
}

fn start_request(address: &str) -> Vec<u8> {
    let mut body = Vec::new();
    put_string(&mut body, 1, address);
    put_uint(&mut body, 2, AA_TCP_PORT.into());
    message(WIFI_START_REQUEST, &body)
}

fn info_response(config: &Config) -> Vec<u8> {
    let mut body = Vec::new();
    put_string(&mut body, 1, &config.ssid);
    put_string(&mut body, 2, &config.passphrase);
    put_string(&mut body, 3, &config.device_id);
    put_uint(&mut body, 4, SECURITY_WPA2_PERSONAL);
    put_uint(&mut body, 5, AP_TYPE_STATIC);
    message(WIFI_INFO_RESPONSE, &body)
}

fn version_response(serial: &str) -> Vec<u8> {
    let mut body = Vec::new();
    put_uint(&mut body, 1, 1); // major
    put_uint(&mut body, 2, 1); // minor
    if !serial.is_empty() {
        put_string(&mut body, 3, serial);
    }
    put_uint(&mut body, 4, 0); // success
    message(WIFI_VERSION_RESPONSE, &body)
}

/* ---- phone names ------------------------------------------------------------ */

/// `smartphone_integrator` key of an Android Auto phone, from its address in the
/// graft's byte order.
pub fn peer_key(sdk: [u8; 6]) -> String {
    let [a, b, c, d, e, f] = sdk;
    format!("aa:{a:02X}:{b:02X}:{c:02X}:{d:02X}:{e:02X}:{f:02X}")
}

/// Asks the graft to call a phone.
fn call(sdk: [u8; 6]) -> BridgeFrame {
    BridgeFrame {
        kind: TYPE_CONNECT_REQUEST,
        generation: 0,
        data: sdk.to_vec(),
    }
}

/// The same for a phone given by its key.
fn call_key(key: &str) -> Option<BridgeFrame> {
    let sdk = crate::wifi_ie::parse_mac(key.strip_prefix("aa:")?).ok()?;
    Some(call(sdk))
}

/* ---- calls asked for by Java ------------------------------------------------ */

struct ProbeFile {
    path: PathBuf,
    last_line: String,
}

impl ProbeFile {

    /// A line not handled yet, and the phone it names in the graft's byte order.
    fn pending(&self) -> Option<(String, [u8; 6])> {
        let text = std::fs::read_to_string(&self.path).ok()?;
        let line = text.lines().next()?.trim();
        if line == self.last_line {
            return None;
        }
        let mut address = crate::wifi_ie::parse_mac(line.split_whitespace().next()?).ok()?;
        address.reverse();
        Some((line.to_string(), address))
    }

    /// The call to make, once per line.
    fn take(&mut self) -> Option<BridgeFrame> {
        let (line, sdk) = self.pending()?;
        self.last_line = line;
        Some(call(sdk))
    }

    /// Consumes the pending line if it names this phone.
    fn take_for(&mut self, key: &str) -> bool {
        match self.pending() {
            Some((line, sdk)) if peer_key(sdk) == key => {
                self.last_line = line;
                true
            }
            _ => false,
        }
    }
}

/* ---- the link --------------------------------------------------------------- */

/// What the rest of the daemon is doing, as far as an invitation goes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Surroundings {
    /// Nothing else is going on.
    Free,
    /// The access point or the HMI is still starting: invite later.
    Starting,
    /// A cable or CarPlay is in use: drop the invitation.
    InUse,
}

pub struct Handshake {
    state: Arc<AaState>,
    generation: Option<u32>,
    key: String,
    /// The phone is connected and has not been invited yet.
    invite: bool,
    invited_at: Option<u64>,
    reconnected_at: Option<u64>,
    idle_since: Option<u64>,
    release_sent_at: Option<u64>,
    /// The graft is calling an Android phone until then, at the latest.
    call_until: u64,
    /// Outlives the link: the phone reconnects within a second.
    cooldown_until: u64,
    received: Vec<u8>,
    outbound: Vec<BridgeFrame>,
    probe: ProbeFile,
}

impl Handshake {
    pub fn new(state: Arc<AaState>) -> Self {
        let probe = ProbeFile {
            path: state.probe_path(),
            last_line: String::new(),
        };
        Self {
            state,
            generation: None,
            key: String::new(),
            invite: false,
            invited_at: None,
            reconnected_at: None,
            idle_since: None,
            release_sent_at: None,
            call_until: 0,
            cooldown_until: 0,
            received: Vec::new(),
            outbound: Vec::new(),
            probe,
        }
    }

    fn is_connected(&self) -> bool {
        self.generation.is_some()
    }

    /// The graft's RFCOMM slot is taken, or about to be. A CarPlay dial sent
    /// now would fail, or cancel the call.
    pub fn holds_slot(&self, now: u64) -> bool {
        self.is_connected() || now < self.call_until
    }

    fn call(&mut self, frame: BridgeFrame, now: u64) {
        crate::wlog!("[aa-bt] calling the phone");
        self.call_until = now.saturating_add(CALL_MS);
        self.outbound.push(frame);
    }

    pub fn take_outbound(&mut self) -> Vec<BridgeFrame> {
        std::mem::take(&mut self.outbound)
    }

    fn clear_link(&mut self) {
        self.generation = None;
        self.key.clear();
        self.invite = false;
        self.invited_at = None;
        self.reconnected_at = None;
        self.idle_since = None;
        self.release_sent_at = None;
        self.call_until = 0;
        self.received.clear();
    }

    fn send(&mut self, generation: u32, bytes: &[u8]) {
        for chunk in bytes.chunks(MAX_DATA) {
            self.outbound.push(BridgeFrame {
                kind: TYPE_DATA,
                generation,
                data: chunk.to_vec(),
            });
        }
    }

    fn hang_up(&mut self, generation: u32) {
        self.outbound.push(BridgeFrame {
            kind: TYPE_DISCONNECTED,
            generation,
            data: Vec::new(),
        });
    }

    fn note_refusal(&mut self, now: u64) {
        let wait = match self.state.take_refusal() {
            Some(std::io::ErrorKind::PermissionDenied) => DENIED_COOLDOWN_MS,
            Some(_) => BUSY_COOLDOWN_MS,
            None => return,
        };
        self.cooldown_until = self.cooldown_until.max(now.saturating_add(wait));
    }

    pub fn handle(&mut self, frame: BridgeFrame, config: &Config, now: u64) {
        match frame.kind {
            TYPE_CONNECTED => self.connected(frame, now),
            TYPE_DISCONNECTED if self.generation == Some(frame.generation) => {
                crate::wlog!("[aa-bt] RFCOMM disconnected gen={}", frame.generation);
                self.clear_link();
            }
            TYPE_DATA if self.generation == Some(frame.generation) => {
                self.received.extend_from_slice(&frame.data);
                if self.answer(frame.generation, config).is_none() {
                    crate::wlog!("[aa-bt] oversized message; disconnecting");
                    self.received.clear();
                    self.hang_up(frame.generation);
                }
            }
            _ => {}
        }
    }

    fn connected(&mut self, frame: BridgeFrame, now: u64) {
        self.clear_link();
        let address = <[u8; 6]>::try_from(frame.data.as_slice());
        let (true, Ok(address)) = (self.state.is_enabled(), address) else {
            crate::wlog!("[aa-bt] RFCOMM gen={} refused: off, or unknown phone", frame.generation);
            self.hang_up(frame.generation);
            return;
        };
        crate::wlog!("[aa-bt] RFCOMM connected gen={}", frame.generation);
        self.generation = Some(frame.generation);
        self.key = peer_key(address);
        if self.state.is_session_active() {
            // Bluetooth can drop and return during a session. An invitation
            // would make the phone end the session that is running.
            self.reconnected_at = Some(now);
            return;
        }
        self.state.set_last_peer(Some(self.key.clone()));
        self.invite = true;
    }

    /// Answers every complete message; None if one is too long.
    fn answer(&mut self, generation: u32, config: &Config) -> Option<()> {
        while let [l0, l1, t0, t1, rest @ ..] = self.received.as_slice() {
            let length = usize::from(u16::from_be_bytes([*l0, *l1]));
            let kind = u16::from_be_bytes([*t0, *t1]);
            if length > MAX_PAYLOAD {
                return None;
            }
            let Some(payload) = rest.get(..length) else {
                break;
            };
            let reply = match kind {
                WIFI_INFO_REQUEST => info_response(config),
                WIFI_VERSION_REQUEST => version_response(&config.serial),
                WIFI_START_RESPONSE => {
                    crate::wlog!("[aa-bt] invitation answered, status {:?}", read_uint(payload, 3));
                    Vec::new()
                }
                WIFI_CONNECT_STATUS => {
                    crate::wlog!("[aa-bt] Wi-Fi join, status {:?}", read_uint(payload, 1));
                    Vec::new()
                }
                other => {
                    crate::wlog!("[aa-bt] ignoring message type {other}, {length} bytes");
                    Vec::new()
                }
            };
            self.received.drain(..4 + length);
            self.send(generation, &reply);
        }
        Some(())
    }

    fn send_invitation(&mut self, config: &Config, now: u64) {
        let Some(generation) = self.generation else {
            return;
        };
        self.invite = false;
        self.reconnected_at = None;
        self.invited_at = Some(now);
        self.idle_since = Some(now);
        self.state.set_last_peer(Some(self.key.clone()));
        self.send(generation, &start_request(&config.ip_address));
    }

    /// Sends the invitation when its time has come. The phone starts a short
    /// timer when it gets one, so it is held back until everything is up.
    pub fn tick(&mut self, config: &Config, now: u64, surroundings: Surroundings) {
        self.note_refusal(now);
        if !self.state.is_enabled() {
            if let Some(generation) = self.generation {
                self.hang_up(generation);
                self.clear_link();
            }
            return;
        }
        if self.state.is_session_active() {
            self.invite = false;
            self.idle_since = None;
            return;
        }
        if surroundings == Surroundings::Free
            && let Some(at) = self.reconnected_at.take()
            && now.saturating_sub(at) <= RECONNECT_WINDOW_MS
            && self.state.last_peer().as_deref() == Some(&self.key)
        {
            // The session ended after Bluetooth came back. Java's request for
            // this phone is answered on the link that is already open.
            self.invite |= self.probe.take_for(&self.key);
        }
        if !self.invite {
            return;
        }
        if surroundings == Surroundings::InUse || now < self.cooldown_until {
            crate::wlog!(
                "[aa-bt] not inviting the phone: {surroundings:?}, {} ms of cooldown left",
                self.cooldown_until.saturating_sub(now)
            );
            self.invite = false;
        } else if surroundings == Surroundings::Free {
            self.send_invitation(config, now);
        }
    }

    /// Calls the phone Java asked for, if the link is free.
    pub fn call_requested(&mut self, now: u64) {
        if self.state.is_enabled()
            && !self.holds_slot(now)
            && !self.state.is_session_active()
            && let Some(frame) = self.probe.take()
        {
            self.call(frame, now);
        }
    }

    /// The user picked this phone in the menu: invite it, or call it if there is
    /// no link and the slot is free (`may_call`).
    pub fn manual_connect(&mut self, key: &str, config: &Config, now: u64, may_call: bool) {
        let _ = self.state.take_refusal();
        self.cooldown_until = 0;
        if self.key == key
            && !self.state.is_session_active()
            && self
                .invited_at
                .is_none_or(|at| now.saturating_sub(at) >= MANUAL_INTERVAL_MS)
        {
            self.send_invitation(config, now);
        }
        if may_call
            && !self.holds_slot(now)
            && let Some(frame) = call_key(key)
        {
            self.call(frame, now);
        }
    }

    /// Asks the graft to close a link that is not in use, so that CarPlay can
    /// have the slot: after a while, or at once if the user picked an iPhone.
    pub fn release_idle(&mut self, now: u64, carplay_wanted: bool) {
        if carplay_wanted {
            self.call_until = 0;
        }
        let Some(generation) = self.generation else {
            return;
        };
        if self.state.is_session_active() {
            return;
        }
        if carplay_wanted {
            self.invite = false;
        } else if self.invite {
            return;
        }
        let idle_since = *self.idle_since.get_or_insert(now);
        let idle = now.saturating_sub(idle_since) >= IDLE_RELEASE_MS;
        let asked = self
            .release_sent_at
            .is_some_and(|at| now.saturating_sub(at) < crate::RFCOMM_DISCONNECT_RETRY_MS);
        if (idle || carplay_wanted) && !asked {
            crate::wlog!("[aa-bt] releasing idle RFCOMM gen={generation}");
            self.release_sent_at = Some(now);
            self.hang_up(generation);
        }
    }

    /// The user deleted this phone. A running session is left alone.
    pub fn forget(&mut self, key: &str) {
        if !key.starts_with("aa:") {
            return;
        }
        self.probe.take_for(key);
        if self.state.is_session_active() {
            return;
        }
        if self.key == key {
            self.invite = false;
            self.reconnected_at = None;
        }
        if self.state.last_peer().as_deref() == Some(key) {
            self.state.set_last_peer(None);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Surroundings::{Free, InUse, Starting};
    use super::*;
    use std::io::ErrorKind;

    const SDK: [u8; 6] = [0x06, 0x05, 0x04, 0x03, 0x02, 0x01];
    const KEY: &str = "aa:06:05:04:03:02:01";

    fn config() -> Config {
        crate::carplay_control::testing::config()
    }

    fn handshake() -> Handshake {
        let state = Arc::new(AaState::default());
        state.set_enabled(true);
        state.set_probe_path("/nonexistent/aa_bt_probe".into());
        Handshake::new(state)
    }

    /// A handshake whose probe file holds `line`.
    fn with_probe(tag: &str, line: &str) -> (Handshake, PathBuf) {
        let path = std::env::temp_dir().join(format!("aa_probe_{tag}_{}", std::process::id()));
        std::fs::write(&path, line).unwrap();
        let state = Arc::new(AaState::default());
        state.set_enabled(true);
        state.set_probe_path(path.clone());
        (Handshake::new(state), path)
    }

    fn connected(generation: u32) -> BridgeFrame {
        BridgeFrame {
            kind: TYPE_CONNECTED,
            generation,
            data: SDK.to_vec(),
        }
    }

    fn data(generation: u32, bytes: &[u8]) -> BridgeFrame {
        BridgeFrame {
            kind: TYPE_DATA,
            generation,
            data: bytes.to_vec(),
        }
    }

    fn invited(link: &mut Handshake, generation: u32) -> bool {
        let sent = link.take_outbound();
        let wanted = data(generation, &start_request(&config().ip_address));
        assert!(sent.is_empty() || sent == [wanted], "{sent:?}");
        !sent.is_empty()
    }

    #[test]
    fn messages_have_the_expected_bytes() {
        assert_eq!(
            start_request("10.0.0.1"),
            b"\x00\x0d\x00\x01\x0a\x0810.0.0.1\x10\x9d\x29"
        );
        assert_eq!(
            version_response("S1"),
            b"\x00\x0a\x00\x05\x08\x01\x10\x01\x1a\x02S1\x20\x00"
        );
        let mut config = config();
        config.ssid = "AP".into();
        config.passphrase = "p".repeat(200);
        config.device_id = "ID".into();
        let info = info_response(&config);
        assert_eq!(info[..4], [0, 215, 0, 3]);
        assert_eq!(info[4..11], *b"\x0a\x02AP\x12\xc8\x01");
        assert_eq!(info[211..], *b"\x1a\x02ID\x20\x08\x28\x00");
    }

    #[test]
    fn reads_a_status_and_survives_garbage() {
        // Field 1 as a string, 2 as fixed32, 4 as fixed64, then 3 = 300.
        let body = b"\x0a\x01x\x15abcd\x21abcdefgh\x18\xac\x02";
        assert_eq!(read_uint(body, 3), Some(300));
        assert_eq!(read_uint(body, 9), None);
        for bad in [&b"\x18"[..], b"\x18\xff", b"\x0a\x7fx", b"\x0b", b"\x15ab", &[0xff; 12]] {
            assert_eq!(read_uint(bad, 3), None, "{bad:?}");
        }
        assert_eq!(read_uint(b"\x0a\xff\xff\xff\xff\xff\xff\xff\xff\xff\x01", 3), None);
    }

    #[test]
    fn invites_then_answers_the_phone() {
        let mut link = handshake();
        link.handle(connected(9), &config(), 0);
        assert_eq!(link.state.last_peer().as_deref(), Some(KEY));
        link.tick(&config(), 100, Starting);
        assert!(!invited(&mut link, 9), "held back while the access point starts");
        link.tick(&config(), 40_000, Free);
        assert!(invited(&mut link, 9));
        link.tick(&config(), 41_000, Free);
        assert!(!invited(&mut link, 9), "once");

        // Two requests, split at an awkward place, and one unknown message.
        let mut bytes = message(WIFI_INFO_REQUEST, &[]);
        bytes.extend(message(99, b"?"));
        bytes.extend(message(WIFI_VERSION_REQUEST, &[]));
        link.handle(data(9, &bytes[..2]), &config(), 41_001);
        assert!(link.take_outbound().is_empty());
        link.handle(data(8, b"other link"), &config(), 41_002);
        link.handle(data(9, &bytes[2..]), &config(), 41_003);
        let answers = [info_response(&config()), version_response(&config().serial)];
        assert_eq!(link.take_outbound(), answers.map(|bytes| data(9, &bytes)));

        // A length no message has.
        link.handle(data(9, &[0xff, 0xff, 0, 2]), &config(), 41_004);
        assert_eq!(link.take_outbound()[0].kind, TYPE_DISCONNECTED);
    }

    #[test]
    fn off_means_no_link() {
        let mut link = handshake();
        link.state.set_enabled(false);
        link.handle(connected(3), &config(), 0);
        assert_eq!(link.take_outbound()[0].kind, TYPE_DISCONNECTED);
        assert!(!link.is_connected() && link.state.last_peer().is_none());

        link.state.set_enabled(true);
        link.handle(connected(4), &config(), 0);
        link.state.set_enabled(false);
        link.tick(&config(), 1, Free);
        assert_eq!(link.take_outbound()[0].kind, TYPE_DISCONNECTED);
        assert!(!link.is_connected());
    }

    #[test]
    fn a_running_session_is_never_invited_over() {
        let mut link = handshake();
        link.state.set_last_peer(Some("aa:02:00:00:AA:00:01".into()));
        link.state.set_session_active(true);
        link.handle(connected(7), &config(), 0);
        link.tick(&config(), 1, Free);
        link.manual_connect(KEY, &config(), 2, true);
        link.release_idle(60_000, true);
        assert!(!invited(&mut link, 7));
        assert_eq!(link.state.last_peer().as_deref(), Some("aa:02:00:00:AA:00:01"));

        // The session starts between the connection and the invitation.
        link.state.set_session_active(false);
        link.handle(connected(8), &config(), 70_000);
        link.state.set_session_active(true);
        link.tick(&config(), 70_001, Free);
        link.state.set_session_active(false);
        link.tick(&config(), 70_002, Free);
        assert!(!invited(&mut link, 8));
        link.manual_connect(KEY, &config(), 70_003, true);
        assert!(invited(&mut link, 8), "a tap still works");
        link.manual_connect(KEY, &config(), 75_000, true);
        assert!(!invited(&mut link, 8), "but not in a burst");
    }

    #[test]
    fn a_cable_or_carplay_cancels_the_invitation() {
        let mut link = handshake();
        link.handle(connected(1), &config(), 0);
        link.tick(&config(), 1, InUse);
        link.tick(&config(), 2, Free);
        assert!(!invited(&mut link, 1));
    }

    #[test]
    fn a_refusal_stops_the_reconnect_loop() {
        for (kind, wait) in [
            (ErrorKind::PermissionDenied, DENIED_COOLDOWN_MS),
            (ErrorKind::WouldBlock, BUSY_COOLDOWN_MS),
        ] {
            let mut link = handshake();
            link.state.note_refusal(kind);
            for (generation, now) in [(3, 1_000), (5, 1_000 + wait - 1)] {
                link.handle(connected(generation), &config(), now);
                link.tick(&config(), now, Free);
                assert!(!invited(&mut link, generation), "{kind:?} at {now}");
            }
            link.handle(connected(7), &config(), 1_000 + wait);
            link.tick(&config(), 1_000 + wait, Free);
            assert!(invited(&mut link, 7));
        }
        let mut link = handshake();
        link.handle(connected(1), &config(), 0);
        link.state.note_refusal(ErrorKind::PermissionDenied);
        link.tick(&config(), 0, Free);
        link.manual_connect(KEY, &config(), 1, true);
        assert!(invited(&mut link, 1), "a tap overrides the wait");
    }

    #[test]
    fn an_idle_link_gives_the_slot_back() {
        let hangups = |link: &mut Handshake| {
            let sent = link.take_outbound();
            sent.iter().filter(|f| f.kind == TYPE_DISCONNECTED).count()
        };
        let mut link = handshake();
        link.handle(connected(1), &config(), 0);
        link.release_idle(60_000, false);
        assert_eq!(hangups(&mut link), 0, "still waiting to invite");
        link.tick(&config(), 60_000, Free);
        link.release_idle(60_000 + IDLE_RELEASE_MS - 1, false);
        assert_eq!(hangups(&mut link), 0);
        link.release_idle(60_000 + IDLE_RELEASE_MS, false);
        link.release_idle(60_000 + IDLE_RELEASE_MS + 100, false);
        assert_eq!(hangups(&mut link), 1, "asked once");
        link.release_idle(60_000 + IDLE_RELEASE_MS + 5_000, false);
        assert_eq!(hangups(&mut link), 1, "and again if nothing happens");

        link.handle(connected(2), &config(), 100_000);
        link.release_idle(100_001, true);
        assert_eq!(hangups(&mut link), 1, "at once when the user picks an iPhone");
        link.tick(&config(), 100_002, Free);
        assert!(!invited(&mut link, 2));
    }

    #[test]
    fn calls_the_phone_java_names_once() {
        let (mut link, path) = with_probe("once", "01:02:03:04:05:06 1000 1\n");
        link.state.set_enabled(false);
        link.call_requested(0);
        assert!(link.take_outbound().is_empty());
        link.state.set_enabled(true);
        link.call_requested(0);
        link.call_requested(CALL_MS);
        assert_eq!(link.take_outbound(), [call(SDK)]);
        std::fs::write(&path, "nonsense 1000 2\n").unwrap();
        link.call_requested(CALL_MS);
        assert!(link.take_outbound().is_empty());
        std::fs::write(&path, "01:02:03:04:05:06 1000 3\n").unwrap();
        link.handle(connected(1), &config(), CALL_MS);
        link.call_requested(CALL_MS);
        assert!(link.take_outbound().is_empty(), "the slot is taken");
        link.clear_link();
        link.call_requested(CALL_MS);
        assert_eq!(link.take_outbound(), [call(SDK)]);
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn a_call_holds_the_slot_until_it_ends() {
        let mut link = handshake();
        link.manual_connect("bt:06:05:04:03:02:01", &config(), 0, true);
        link.manual_connect(KEY, &config(), 0, false);
        assert!(!link.holds_slot(0) && link.take_outbound().is_empty());
        link.manual_connect(KEY, &config(), 0, true);
        link.manual_connect(KEY, &config(), 1, true);
        assert_eq!(link.take_outbound(), [call(SDK)]);
        assert!(link.holds_slot(CALL_MS - 1) && !link.holds_slot(CALL_MS));
        link.release_idle(1, true);
        assert!(!link.holds_slot(1), "an iPhone picked in the menu does not wait");
        link.manual_connect(KEY, &config(), 2, true);
        link.handle(connected(1), &config(), 3);
        assert!(link.holds_slot(CALL_MS * 2));
        link.clear_link();
        assert!(!link.holds_slot(4));
    }

    #[test]
    fn a_link_restored_during_a_session_serves_the_next_call() {
        let (mut link, path) = with_probe("restored", "01:02:03:04:05:06 1000 1\n");
        link.state.set_last_peer(Some(KEY.into()));
        for (generation, ended_after, wanted) in [(1, 4_000, true), (2, 11_000, false)] {
            std::fs::write(&path, format!("01:02:03:04:05:06 1000 {generation}\n")).unwrap();
            link.state.set_session_active(true);
            link.handle(connected(generation), &config(), 0);
            link.tick(&config(), 1, Free);
            link.state.set_session_active(false);
            link.tick(&config(), ended_after, Free);
            assert_eq!(invited(&mut link, generation), wanted);
            link.tick(&config(), ended_after + 1, Free);
            assert!(!invited(&mut link, generation));
        }
        // Another phone's line stays for later.
        std::fs::write(&path, "01:02:03:04:05:07 1000 3\n").unwrap();
        link.state.set_session_active(true);
        link.handle(connected(3), &config(), 0);
        link.state.set_session_active(false);
        link.tick(&config(), 1, Free);
        assert!(!invited(&mut link, 3) && link.probe.pending().is_some());
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn a_deleted_phone_is_not_invited() {
        let (mut link, path) = with_probe("deleted", "01:02:03:04:05:06 1000 1\n");
        link.handle(connected(1), &config(), 0);
        link.forget("aa:01:02:03:04:05:06");
        link.forget("bt:06:05:04:03:02:01");
        assert!(link.invite && link.probe.pending().is_some());
        link.forget(KEY);
        link.tick(&config(), 1, Free);
        assert!(!invited(&mut link, 1) && link.probe.pending().is_none());
        assert_eq!(link.state.last_peer(), None);
        std::fs::remove_file(path).unwrap();
    }
}
