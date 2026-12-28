//! What the Android Auto bridge, the settings client and the Bluetooth loop
//! have to tell each other. One per `ReceiverWorker`.

use std::io;
use std::path::PathBuf;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};

/// Where a phone running wireless Android Auto connects.
pub const AA_TCP_PORT: u16 = 5277;

#[derive(Default)]
pub struct AaState {
    enabled: AtomicBool,
    session: AtomicBool,
    last_peer: Mutex<Option<String>>,
    refusal: Mutex<Option<io::ErrorKind>>,
    probe_path: Mutex<Option<PathBuf>>,
}

impl AaState {
    /// Wireless Android Auto is on in the settings. Off until they say so.
    pub fn is_enabled(&self) -> bool {
        self.enabled.load(Ordering::Acquire)
    }

    pub fn set_enabled(&self, enabled: bool) {
        self.enabled.store(enabled, Ordering::Release);
    }

    /// A phone is on the bridge, from its TCP connection to the end of the relay.
    pub fn is_session_active(&self) -> bool {
        self.session.load(Ordering::Acquire)
    }

    pub(crate) fn set_session_active(&self, active: bool) {
        self.session.store(active, Ordering::Release);
    }

    /// SI key of the last phone that opened the Bluetooth handshake.
    pub fn last_peer(&self) -> Option<String> {
        self.last_peer.lock().ok()?.clone()
    }

    pub fn set_last_peer(&self, key: Option<String>) {
        if let Ok(mut peer) = self.last_peer.lock() {
            *peer = key;
        }
    }

    /// Java names a phone to call here: `<address as shown> <time> <sequence>`.
    pub fn probe_path(&self) -> PathBuf {
        let path = self.probe_path.lock().ok().and_then(|path| path.clone());
        path.unwrap_or_else(|| "/tmp/aa_bt_probe".into())
    }

    #[cfg(test)]
    pub(crate) fn set_probe_path(&self, path: PathBuf) {
        *self.probe_path.lock().unwrap() = Some(path);
    }

    pub fn note_refusal(&self, kind: io::ErrorKind) {
        if let Ok(mut refusal) = self.refusal.lock() {
            *refusal = Some(kind);
        }
    }

    /// Why SI last turned a phone away, once.
    pub fn take_refusal(&self) -> Option<io::ErrorKind> {
        self.refusal.lock().ok()?.take()
    }
}
