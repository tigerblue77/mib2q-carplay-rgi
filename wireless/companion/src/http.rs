//! The little of HTTP/1.1 that the page needs: one request per connection, no chunked body.

use std::io::{BufRead, BufReader, Error, ErrorKind, Read, Result, Write};
use std::net::TcpStream;
use std::time::Duration;

const HEAD_BYTES: u64 = 8 * 1024;
const IDLE: Duration = Duration::from_secs(15);

pub struct Request {
    pub method: String,
    pub path: String,
    pub host: String,
    /// `X-Session`, that only our page sends: a browser does not let another site add a header.
    pub session: Option<String>,
    pub length: u64,
    stream: BufReader<TcpStream>,
}

impl Request {
    /// `None` when the browser opened a connection ahead of time and did not use it.
    pub fn read(stream: TcpStream) -> Result<Option<Self>> {
        stream.set_read_timeout(Some(IDLE))?;
        stream.set_write_timeout(Some(IDLE))?;
        let mut stream = BufReader::new(stream);
        let mut head = String::new();
        let mut limited = stream.by_ref().take(HEAD_BYTES);
        while !head.ends_with("\r\n\r\n") {
            if limited.read_line(&mut head)? == 0 {
                return if head.is_empty() { Ok(None) } else { Err(invalid("request head")) };
            }
        }
        let mut lines = head.split("\r\n");
        let mut first = lines.next().unwrap_or("").split(' ');
        let (Some(method), Some(path), Some("HTTP/1.1"), None) =
            (first.next(), first.next(), first.next(), first.next())
        else {
            return Err(invalid("request line"));
        };
        let mut request = Self {
            method: method.into(),
            path: path.into(),
            host: String::new(),
            session: None,
            length: 0,
            stream,
        };
        for line in lines.filter(|line| !line.is_empty()) {
            let (name, value) = line.split_once(':').ok_or_else(|| invalid("header"))?;
            let value = value.trim();
            match name.to_ascii_lowercase().as_str() {
                "host" => request.host = value.into(),
                "x-session" => request.session = Some(value.into()),
                "content-length" => {
                    request.length = value.parse().map_err(|_| invalid("content-length"))?;
                }
                "transfer-encoding" => return Err(invalid("transfer-encoding")),
                _ => {}
            }
        }
        Ok(Some(request))
    }

    /// The body, to be read once.
    pub fn body(&mut self) -> impl Read {
        self.stream.by_ref().take(self.length)
    }

    /// The body as text, refused beyond `limit` bytes.
    pub fn text(&mut self, limit: u64) -> Result<String> {
        if self.length > limit {
            return Err(invalid("body too long"));
        }
        let mut text = String::new();
        self.body().read_to_string(&mut text)?;
        if text.len() as u64 != self.length {
            return Err(ErrorKind::UnexpectedEof.into());
        }
        Ok(text)
    }

    pub fn reply(&self, status: u16, kind: &str, body: &[u8]) -> Result<()> {
        let reason = match status {
            200 => "OK",
            202 => "Accepted",
            400 => "Bad Request",
            403 => "Forbidden",
            404 => "Not Found",
            409 => "Conflict",
            421 => "Misdirected Request",
            504 => "Gateway Timeout",
            _ => "Error",
        };
        let head = format!(
            "HTTP/1.1 {status} {reason}\r\n\
             Content-Type: {kind}\r\n\
             Content-Length: {}\r\n\
             Connection: close\r\n\
             Cache-Control: no-store\r\n\
             Referrer-Policy: no-referrer\r\n\
             X-Content-Type-Options: nosniff\r\n\
             Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline'; \
             style-src 'unsafe-inline'; connect-src 'self'; img-src data:; form-action 'none'; \
             base-uri 'none'; frame-ancestors 'none'\r\n\r\n",
            body.len()
        );
        let mut stream = self.stream.get_ref();
        stream.write_all(head.as_bytes())?;
        stream.write_all(body)?;
        stream.flush()
    }

    pub fn reply_text(&self, status: u16, text: &str) -> Result<()> {
        self.reply(status, "text/plain; charset=utf-8", text.as_bytes())
    }
}

fn invalid(what: &str) -> Error {
    Error::new(ErrorKind::InvalidData, what)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::{Shutdown, TcpListener};

    fn parse(bytes: &[u8]) -> Result<Option<Request>> {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let mut client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        client.write_all(bytes).unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        Request::read(listener.accept().unwrap().0)
    }

    #[test]
    fn reads_a_request_and_its_body() {
        let mut request =
            parse(b"POST /api/login HTTP/1.1\r\nHOST: a:1\r\nx-session:\r\nContent-Length: 6\r\n\r\n123456")
                .unwrap()
                .unwrap();
        assert_eq!((request.method.as_str(), request.path.as_str()), ("POST", "/api/login"));
        assert_eq!((request.host.as_str(), request.session.as_deref()), ("a:1", Some("")));
        assert_eq!(request.text(6).unwrap(), "123456");
    }

    #[test]
    fn refuses_what_it_does_not_know() {
        assert!(parse(b"").unwrap().is_none());
        for bad in [
            "GET / HTTP/1.0\r\n\r\n",
            "GET /\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: a\r\n",
            "GET / HTTP/1.1\r\nnothing\r\n\r\n",
            "POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
            "POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n",
            &format!("GET / HTTP/1.1\r\nA: {}\r\n\r\n", "b".repeat(9000)),
        ] {
            assert!(parse(bad.as_bytes()).is_err(), "{bad}");
        }
        let short = b"POST / HTTP/1.1\r\nContent-Length: 9\r\n\r\n123";
        assert!(parse(short).unwrap().unwrap().text(4).is_err());
        assert!(parse(short).unwrap().unwrap().text(9).is_err());
    }
}
