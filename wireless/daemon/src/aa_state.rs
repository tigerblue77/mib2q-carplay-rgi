//! What the Android Auto bridge, the settings client and the Bluetooth loop
//! have to tell each other. One per `ReceiverWorker`.

use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};

#[derive(Default)]
pub struct AaState {
    enabled: AtomicBool,
    session: AtomicBool,
    last_peer: Mutex<Option<String>>,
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
}
