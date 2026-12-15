"""Offline QGIS 3.x smoke test. Run with the Python distributed with QGIS."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qgis.PyQt.QtCore import QEventLoop, QTimer
from qgis.PyQt.QtWidgets import QMainWindow
from qgis.core import QgsApplication, QgsTask

from qgis_addressx.api import AddressXError, Client, SERVERS, qgis_http
from qgis_addressx.plugin import AddressDialog, result_layer, write_results


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, code, body=b"", location=None):
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

    def do_GET(self):
        if self.path == "/redirect":
            self.send(302, location="/unexpected")
        elif self.path == "/large":
            self.send(200, b"a" * 150_000)
        else:
            self.server.received.append(self.path)
            self.send(403, b'{"status":"FAILED"}')

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        assert json.loads(body) == {"test": "София"}
        assert self.headers["Authorization"] == "Bearer synthetic"
        self.send(200, body)


class Interface:
    def __init__(self):
        self.window = QMainWindow()

    def mainWindow(self):
        return self.window


def check_transport(task, base):
    assert qgis_http(base + "/get", None, "synthetic")[0] == 403
    response = qgis_http(base + "/post", {"test": "София"}, "synthetic")
    assert response[0] == 200 and json.loads(response[1])["test"] == "София"
    assert qgis_http(base + "/redirect", None, "synthetic")[0] == 302
    try:
        qgis_http(base + "/large", None, "synthetic", max_bytes=1024)
    except AddressXError:
        pass
    else:
        raise AssertionError("Oversized response was accepted")
    return True


def run():
    app = QgsApplication([], False)
    app.initQgis()
    ui = AddressDialog(Interface())
    assert ui.tabs.count() == 5
    ui.set_mode(True)
    assert ui.tabs.tabText(4) == "Кредити"
    layer = result_layer("Test")
    write_results(layer, [("1", "София", "OK", {"x": 23.3, "y": 42.6})])
    assert layer.featureCount() == 1
    assert Client(SERVERS[0], "", "").allowed("nearest-feature")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.received = []
        Thread(target=server.serve_forever, daemon=True).start()
        loop = QEventLoop()
        outcome = []

        def done(error, result=None):
            outcome.append((error, result))
            loop.quit()

        work = QgsTask.fromFunction("Offline AddressX transport", check_transport, on_finished=done,
                                    base=f"http://127.0.0.1:{server.server_port}")
        QgsApplication.taskManager().addTask(work)
        QTimer.singleShot(20_000, loop.quit)
        loop.exec_()
        server.shutdown()
        assert outcome and outcome[0][1] is True, outcome
        assert server.received == ["/get"], server.received
    ui.dispose()
    app.processEvents()
    print("QGIS smoke test passed", flush=True)


if __name__ == "__main__":
    run()
