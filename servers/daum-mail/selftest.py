# 서버의 순수 함수 자체 점검: uv run --with mcp python selftest.py
import email
from server import compose, header, mutf7_decode, mutf7_encode, text_body
for name in ["INBOX", "보낸편지함", "스팸 & 기타", "Archive/2026 영수증"]:
    enc = mutf7_encode(name)
    assert enc.isascii(), enc
    assert mutf7_decode(enc) == name, (name, enc)
assert mutf7_decode("&vPSwuNO4ycDVaA-") == "보낸편지함"
m = email.message_from_bytes('Content-Type: text/html; charset="utf-8"\n\n<p>안녕&amp;하세요</p><script>x</script>'.encode())
assert text_body(m) == "안녕&하세요", text_body(m)
d = compose("me@example.com", [], "초안 제목", "본문입니다", None)
assert d["To"] is None and d["Cc"] is None
d = email.message_from_bytes(d.as_bytes())
assert header(d["Subject"]) == "초안 제목" and text_body(d).strip() == "본문입니다"
print("selftest ok")
