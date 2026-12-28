//! What the Android Auto bridge, the settings client and the Bluetooth loop
//! have to tell each other. One per `ReceiverWorker`.

use std::io;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};

/// Where a phone running wireless Android Auto connects.
pub const AA_TCP_PORT: u16 = 5277;

/// The btstack graft registers the Android Auto Bluetooth service only if this
/// file exists when btstack starts, so a change of the setting takes effect at
/// the next MMI start. `/mnt/persist` is writable, unlike `/mnt/app`.
pub const AA_OPT_IN_PATH: &str = "/mnt/persist/carplay/aa_wireless.on";

/// Make the opt-in file match the setting. Nothing is written when it already does.
pub fn sync_opt_in(enabled: bool, path: &Path) -> io::Result<()> {
    if enabled == path.exists() {
        return Ok(());
    }
    if !enabled {
        return std::fs::remove_file(path);
    }
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir)?;
    }
    std::fs::write(path, "1\n")
}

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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn opt_in_file_follows_the_setting() {
        let dir = std::env::temp_dir().join(format!("aa-opt-in-{}", std::process::id()));
        let path = dir.join("carplay/aa_wireless.on");
        sync_opt_in(false, &path).unwrap();
        assert!(!dir.exists(), "off by default writes nothing");
        sync_opt_in(true, &path).unwrap();
        assert!(path.exists());
        let written = std::fs::metadata(&path).unwrap().modified().unwrap();
        sync_opt_in(true, &path).unwrap();
        assert_eq!(std::fs::metadata(&path).unwrap().modified().unwrap(), written);
        sync_opt_in(false, &path).unwrap();
        assert!(!path.exists());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
