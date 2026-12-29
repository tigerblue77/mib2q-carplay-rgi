//! "Save a bug report": the log collection script of the M.I.B. package, run on the unit.

use crate::process::run_script;
use crate::zip::Zip;
use std::io::Read;
use std::sync::Mutex;

/// A report is mostly text; what is larger than this is cut, with its beginning kept.
const FILE_BYTES: u64 = 8 * 1024 * 1024;

/// The menu and the phone can ask at the same time: one after the other.
static COLLECTING: Mutex<()> = Mutex::new(());

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Report {
    Busy,
    Saved,
    NoCard,
    Failed,
}

impl Report {
    /// The word the menu knows it by (CompanionServer.java).
    pub fn word(self) -> &'static str {
        match self {
            Report::Busy => "busy",
            Report::Saved => "saved",
            Report::NoCard => "no_card",
            Report::Failed => "failed",
        }
    }
}

/// Collects the logs on the SD card. Takes up to a few minutes.
pub fn save(script: &str) -> Report {
    let _one = COLLECTING.lock().unwrap();
    let Some(output) = run_script(script, &["report"]) else { return Report::Failed };
    eprint!("{output}");
    result(&output)
}

/// The same report as a zip file for the phone, without an SD card. The script leaves out what must
/// not be published, prints `file=PATH` for the rest, and the files are deleted once they are read.
pub fn zip(script: &str) -> Option<Vec<u8>> {
    let _one = COLLECTING.lock().unwrap();
    let output = run_script(script, &["phone"])?;
    if result(&output) != Report::Saved {
        eprint!("{output}");
        return None;
    }
    let folder = format!("{}/", output.lines().find_map(|line| line.strip_prefix("folder="))?);
    let mut zip = Zip::default();
    for path in output.lines().filter_map(|line| line.strip_prefix("file=")) {
        let Some(name) = path.strip_prefix(&folder) else { continue };
        let mut content = Vec::new();
        match std::fs::File::open(path).and_then(|file| file.take(FILE_BYTES).read_to_end(&mut content)) {
            Ok(_) => zip.add(&format!("carplay_report/{name}"), &content),
            Err(error) => eprintln!("[companion] {path} left out: {error}"),
        }
        let _ = std::fs::remove_file(path);
    }
    Some(zip.finish())
}

fn result(output: &str) -> Report {
    match output.lines().rev().find_map(|line| line.strip_prefix("result=")) {
        Some("saved") => Report::Saved,
        Some("no_card") => Report::NoCard,
        _ => Report::Failed,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_the_result_line() {
        assert_eq!(result("DONE: /fs/sda0/carplay_logs/001\nresult=saved\n"), Report::Saved);
        assert_eq!(result("result=no_card\n"), Report::NoCard);
        assert_eq!(result("FAILED mkdir\n"), Report::Failed);
        assert_eq!(result(""), Report::Failed);
    }
}
