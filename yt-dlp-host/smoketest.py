import subprocess, struct, json, sys, time

msg = json.dumps({"action": "prepare_stream"}).encode("utf-8")
frame = struct.pack("@I", len(msg)) + msg

p = subprocess.Popen(
    [sys.executable, r"C:\yt-dlp-host\host.py"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
)
p.stdin.write(frame)
p.stdin.flush()

# Read the 4-byte length, then that many bytes
raw = p.stdout.read(4)
if len(raw) < 4:
    print("No reply. stderr:")
    print(p.stderr.read().decode(errors="ignore"))
    sys.exit(1)

n = struct.unpack("@I", raw)[0]
reply = json.loads(p.stdout.read(n).decode("utf-8"))
print("Host replied:", reply)

p.stdin.close()
p.wait(timeout=5)