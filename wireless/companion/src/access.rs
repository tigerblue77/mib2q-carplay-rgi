//! Who may use the page: the driver opens it from the MMI, for a limited time, with a code.

use std::io::{Error, ErrorKind, Read, Result};
use std::time::{Duration, Instant};

const OPEN_FOR: Duration = Duration::from_secs(10 * 60);
const TRIES: u32 = 5;

/// One opening of the page. A new one has another code and another session.
pub struct Access {
    code: String,
    tries: u32,
    session: Option<String>,
    until: Instant,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Login {
    /// The session to send with every request. The previous one stops working.
    Accepted(String),
    /// How many tries are left; at 0 the access is closed.
    Refused(u32),
}

impl Access {
    pub fn open(now: Instant) -> Result<Self> {
        Ok(Self { code: new_code()?, tries: TRIES, session: None, until: now + OPEN_FOR })
    }

    pub fn code(&self) -> &str {
        &self.code
    }

    pub fn is_open(&self, now: Instant) -> bool {
        self.tries > 0 && now < self.until
    }

    pub fn login(&mut self, code: &str, now: Instant) -> Result<Login> {
        if !self.is_open(now) {
            return Ok(Login::Refused(0));
        }
        if code != self.code {
            self.tries -= 1;
            return Ok(Login::Refused(self.tries));
        }
        let session: String = random::<16>()?.iter().map(|byte| format!("{byte:02x}")).collect();
        self.tries = TRIES;
        self.session = Some(session.clone());
        self.until = now + OPEN_FOR;
        Ok(Login::Accepted(session))
    }

    pub fn allows(&self, session: &str, now: Instant) -> bool {
        self.is_open(now) && self.session.as_deref() == Some(session)
    }

    /// The phone is in use: the ten minutes start again.
    pub fn used(&mut self, now: Instant) {
        self.until = now + OPEN_FOR;
    }
}

fn random<const N: usize>() -> Result<[u8; N]> {
    let mut bytes = [0; N];
    std::fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    if N >= 4 && bytes.iter().all(|byte| *byte == bytes[0]) {
        return Err(Error::new(ErrorKind::InvalidData, "/dev/urandom is not random"));
    }
    Ok(bytes)
}

fn new_code() -> Result<String> {
    // 64 bits for 20 bits of code: no digit is measurably more likely than another.
    Ok(format!("{:06}", u64::from_le_bytes(random()?) % 1_000_000))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wrong(access: &Access) -> String {
        format!("{:06}", (access.code().parse::<u32>().unwrap() + 1) % 1_000_000)
    }

    #[test]
    fn five_wrong_codes_close_it_even_for_the_right_one() {
        let now = Instant::now();
        let mut access = Access::open(now).unwrap();
        let (right, wrong) = (access.code().to_owned(), wrong(&access));
        for left in (0..TRIES).rev() {
            assert_eq!(access.login(&wrong, now).unwrap(), Login::Refused(left));
        }
        assert!(!access.is_open(now));
        assert_eq!(access.login(&right, now).unwrap(), Login::Refused(0));
    }

    #[test]
    fn a_session_works_until_the_next_login_and_ten_minutes_without_use() {
        let now = Instant::now();
        let mut access = Access::open(now).unwrap();
        assert!(!access.allows("", now));
        let code = access.code().to_owned();
        let Login::Accepted(first) = access.login(&code, now).unwrap() else { panic!() };
        assert!(access.allows(&first, now));
        let Login::Accepted(second) = access.login(&code, now).unwrap() else { panic!() };
        assert!(!access.allows(&first, now) && access.allows(&second, now));
        let later = now + OPEN_FOR - Duration::from_secs(1);
        access.used(later);
        assert!(access.allows(&second, now + OPEN_FOR));
        assert!(!access.allows(&second, later + OPEN_FOR));
    }

    #[test]
    fn codes_have_six_digits_and_differ() {
        let codes: Vec<String> = (0..50).map(|_| new_code().unwrap()).collect();
        assert!(codes.iter().all(|code| code.len() == 6 && code.bytes().all(|b| b.is_ascii_digit())));
        assert!(codes.iter().any(|code| *code != codes[0]));
    }
}
