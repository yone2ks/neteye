"""Local stand-ins for a network device's SSH server, for connection pool tests."""
import socket
import threading

import paramiko

HOST_KEY = paramiko.RSAKey.generate(2048)


class _Server(paramiko.ServerInterface):
    def __init__(self, session):
        self.session = session

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_pty_request(self, *args):
        return True

    def check_channel_shell_request(self, channel):
        return True

    def check_global_request(self, kind, msg):
        self.session["global_requests"].append(kind)
        return False  # like most devices: REQUEST_FAILURE, which is still a reply


class FakeIosServer:
    """Echoes input and prints a prompt; ``reload`` leaves ``[confirm]`` pending.

    Each session records what the client typed (``data``) and the SSH global
    requests it sent (``global_requests``).
    """

    def __init__(self):
        self.sessions = []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            session = {"data": b"", "global_requests": [], "transport": None}
            self.sessions.append(session)
            threading.Thread(target=self._serve, args=(client, session), daemon=True).start()

    def _serve(self, client, session):
        try:
            transport = paramiko.Transport(client)
            session["transport"] = transport
            transport.add_server_key(HOST_KEY)
            transport.start_server(server=_Server(session))
            channel = transport.accept(10)
            if channel is None:
                return
            channel.send("\r\nR1#")
            while True:
                data = channel.recv(1024)
                if not data:
                    return
                session["data"] += data
                channel.send(data)
                if b"reload" in session["data"]:
                    if data.endswith(b"\n"):
                        channel.send("\r\nProceed with reload? [confirm]")
                elif data.endswith(b"\n"):
                    channel.send("\r\nR1#")
        except (OSError, EOFError, paramiko.SSHException):
            return  # client went away (aborted on purpose by the tests)

    def close(self):
        self.listener.close()


class BlackholeRelay:
    """TCP relay that can start discarding all bytes while keeping both sockets
    open: a path that died silently (no RST, no FIN)."""

    def __init__(self, target_port):
        self.target = ("127.0.0.1", target_port)
        self.dropping = threading.Event()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            upstream = socket.create_connection(self.target)
            for src, dst in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(src, dst), daemon=True).start()

    def _pump(self, src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    return
                if not self.dropping.is_set():
                    dst.sendall(data)
        except OSError:
            return

    def drop(self):
        self.dropping.set()

    def close(self):
        self.listener.close()
