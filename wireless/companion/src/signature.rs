//! The signature of a release (scripts/release_signature.py), as `ssh-keygen -Y sign` makes it:
//! PROTOCOL.sshsig of OpenSSH, with an Ed25519 key and SHA-512 only.

use ed25519_compact::{PublicKey, Signature, sha512};

const NAMESPACE: &[u8] = b"mib2q-carplay-release";
const KEY_TYPE: &[u8] = b"ssh-ed25519";
const HASH: &[u8] = b"sha512";

/// The keys of deploy/release/allowed_signers. A line with anything unknown gives no key.
pub fn keys(allowed_signers: &str) -> Vec<Vec<u8>> {
    allowed_signers.lines().filter(|line| !line.trim_start().starts_with('#')).filter_map(key).collect()
}

fn key(line: &str) -> Option<Vec<u8>> {
    let mut words = line.split_whitespace();
    if words.next() != Some("release")
        || words.next() != Some("namespaces=\"mib2q-carplay-release\"")
        || words.next() != Some("ssh-ed25519")
    {
        return None;
    }
    let key = base64(words.next()?)?;
    public_key(&key).is_some().then_some(key)
}

/// Whether one of `keys` signed `message`.
pub fn verify(message: &[u8], armored: &str, keys: &[Vec<u8>]) -> bool {
    check(message, armored, keys).is_some()
}

fn check(message: &[u8], armored: &str, keys: &[Vec<u8>]) -> Option<()> {
    let text = armored
        .trim()
        .strip_prefix("-----BEGIN SSH SIGNATURE-----")?
        .strip_suffix("-----END SSH SIGNATURE-----")?;
    let blob = base64(&text.split_whitespace().collect::<String>())?;
    let mut rest = blob.strip_prefix(b"SSHSIG\0\0\0\x01")?;
    let key = field(&mut rest)?;
    let (namespace, reserved, hash) = (field(&mut rest)?, field(&mut rest)?, field(&mut rest)?);
    let mut signature = field(&mut rest)?;
    if namespace != NAMESPACE || hash != HASH || !rest.is_empty() || field(&mut signature)? != KEY_TYPE {
        return None;
    }
    let bytes = field(&mut signature)?;
    let key = keys.iter().find(|allowed| *allowed == key)?;

    let mut signed = b"SSHSIG".to_vec();
    for part in [namespace, reserved, hash, sha512::Hash::hash(message).as_slice()] {
        signed.extend(u32::try_from(part.len()).ok()?.to_be_bytes());
        signed.extend(part);
    }
    public_key(key)?.verify(signed, &Signature::from_slice(bytes).ok()?).ok()
}

fn public_key(mut blob: &[u8]) -> Option<PublicKey> {
    (field(&mut blob)? == KEY_TYPE).then_some(())?;
    let key = field(&mut blob)?;
    if blob.is_empty() { PublicKey::from_slice(key).ok() } else { None }
}

/// The next string of an SSH message: its length on four bytes, then its content.
fn field<'a>(rest: &mut &'a [u8]) -> Option<&'a [u8]> {
    let (length, after) = rest.split_first_chunk::<4>()?;
    let (field, after) = after.split_at_checked(usize::try_from(u32::from_be_bytes(*length)).ok()?)?;
    *rest = after;
    Some(field)
}

fn base64(text: &str) -> Option<Vec<u8>> {
    let digits = text.trim_end_matches('=');
    let (mut bytes, mut bits, mut held) = (Vec::new(), 0u32, 0);
    for digit in digits.bytes() {
        let value = match digit {
            b'A'..=b'Z' => digit - b'A',
            b'a'..=b'z' => digit - b'a' + 26,
            b'0'..=b'9' => digit - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return None,
        };
        bits = bits << 6 | u32::from(value);
        held += 6;
        if held >= 8 {
            held -= 8;
            bytes.push((bits >> held) as u8);
        }
    }
    (text.len().is_multiple_of(4) && text.len() - digits.len() <= 2).then_some(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SIGNERS: &str = include_str!("../tests/signed/allowed_signers");
    const MANIFEST: &[u8] = include_bytes!("../tests/signed/manifest.sha256");
    const SIGNATURE: &str = include_str!("../tests/signed/manifest.sha256.sig");

    #[test]
    fn accepts_what_ssh_keygen_signed() {
        assert!(verify(MANIFEST, SIGNATURE, &keys(SIGNERS)));
        assert!(verify(MANIFEST, &SIGNATURE.replace('\n', "\r\n"), &keys(SIGNERS)));
    }

    #[test]
    fn refuses_everything_else() {
        let keys = keys(SIGNERS);
        assert!(!verify(b"another manifest", SIGNATURE, &keys));
        assert!(!verify(MANIFEST, SIGNATURE, &[]));
        assert!(!verify(MANIFEST, "", &keys));
        for other in [
            include_str!("../tests/signed/other_key.sig"),
            include_str!("../tests/signed/other_namespace.sig"),
            include_str!("../tests/signed/sha256.sig"),
        ] {
            assert!(!verify(MANIFEST, other, &keys));
        }
        // Any other digit in the signature itself, and any end that is missing.
        let lines: Vec<&str> = SIGNATURE.lines().collect();
        let body = lines[1..lines.len() - 1].concat();
        let armor = |body: &str| format!("{}\n{body}\n{}\n", lines[0], lines[lines.len() - 1]);
        assert!(verify(MANIFEST, &armor(&body), &keys));
        for at in 0..body.trim_end_matches('=').len() - 1 {
            let mut changed = body.clone().into_bytes();
            changed[at] = if changed[at] == b'A' { b'B' } else { b'A' };
            assert!(!verify(MANIFEST, &armor(std::str::from_utf8(&changed).unwrap()), &keys), "{at}");
            assert!(!verify(MANIFEST, &armor(&body[..at]), &keys), "{at}");
        }
    }

    #[test]
    fn a_line_with_anything_unknown_gives_no_key() {
        let line = SIGNERS.lines().find(|line| line.starts_with("release")).unwrap();
        assert_eq!(keys(line).len(), 1);
        for bad in [
            line.replace("release ", "someone "),
            line.replace("namespaces", "cert-authority,namespaces"),
            line.replace("namespaces=\"mib2q-carplay-release\" ", ""),
            line.replace("ssh-ed25519 ", "ssh-rsa "),
            line.replace("AAAAC3", "AAAAC4"),
            format!("# {line}"),
        ] {
            assert!(keys(&bad).is_empty(), "{bad}");
        }
    }

    /// Otherwise a release signed with that key would be refused by every car.
    #[test]
    fn every_key_of_the_repository_is_understood() {
        let signers = include_str!("../../../deploy/release/allowed_signers");
        let lines = signers.lines().filter(|line| !line.trim().is_empty() && !line.starts_with('#')).count();
        assert_eq!(keys(signers).len(), lines);
    }
}
