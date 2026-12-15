# SPDX-License-Identifier: GPL-2.0-or-later
"""AddressX transport and response handling independent of the QGIS GUI."""
import json
import math
import re
import time
from urllib.parse import urlencode

from qgis.PyQt.QtCore import QEventLoop, QTimer, QUrl
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest
from qgis.core import QgsNetworkAccessManager


SERVERS = ("https://addrs1.datamap.bg/api/v1", "https://addrs.datamap.bg/api/v1",
           "https://addrs1.datamap.bg:3003/api/v1", "https://addrs.datamap.bg:3003/api/v1")
BATCH_SIZE = 20


SUGGEST = "/addresses/suggest"
DETAIL_METHODS = ("address-data-xy-ext", "address-data-xy")
BATCH_METHODS = ("/address-validation/data-xy-ext", "/address-validation/data-xy")
BATCH_STATUS = "/address-validation/status"
NEAREST = "nearest-feature"
ACTIVITY = "/accounts/activity"


class AddressXError(Exception):
    pass


class Cancelled(AddressXError):
    pass


class HttpError(AddressXError):
    def __init__(self, status, message):
        super().__init__(f"AddressX HTTP {status}. {message}")
        self.status = status


def qgis_http(url, payload, token, timeout_ms=12_000, max_bytes=2_000_000):
    """Use QGIS proxy settings and keep authenticated replies out of the disk cache."""
    request = QNetworkRequest(QUrl(url))
    request.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.ManualRedirectPolicy)
    request.setAttribute(QNetworkRequest.CacheLoadControlAttribute, QNetworkRequest.AlwaysNetwork)
    request.setAttribute(QNetworkRequest.CacheSaveControlAttribute, False)
    request.setRawHeader(b"Accept", b"application/json")
    request.setRawHeader(b"Cache-Control", b"no-store")
    if token:
        request.setRawHeader(b"Authorization", f"Bearer {token}".encode("ascii"))

    manager = QgsNetworkAccessManager.instance()
    if payload is None:
        reply = manager.get(request)
    else:
        request.setRawHeader(b"Content-Type", b"application/json")
        reply = manager.post(request, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    buffer = bytearray()

    def read_available():
        remaining = max_bytes + 1 - len(buffer)
        if remaining > 0 and reply.bytesAvailable() > 0:
            chunk = reply.read(remaining)
            if chunk:
                buffer.extend(bytes(chunk))
        if len(buffer) > max_bytes and not reply.isFinished():
            reply.abort()

    def timeout():
        reply.abort()
        loop.quit()

    reply.readyRead.connect(read_available)
    reply.finished.connect(loop.quit)
    timer.timeout.connect(timeout)
    try:
        if not reply.isFinished():
            timer.start(timeout_ms)
            loop.exec_()
        read_available()
        if len(buffer) > max_bytes:
            raise AddressXError("Отговорът надхвърля допустимия размер.")
        status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
        if status is None or (200 <= status < 300 and reply.error() != QNetworkReply.NoError):
            raise AddressXError("Няма връзка с избрания сървър на AddressX или изтече времето за заявката.")
        return int(status), bytes(buffer)
    finally:
        timer.stop()
        reply.deleteLater()


class Client:
    def __init__(self, base, user, password):
        if base not in SERVERS:
            raise ValueError("Непознат сървър на AddressX.")
        self.base, self.user, self.password = base, user, password
        self.token = ""
        self.expires = 0
        self.denied = set()

    def request(self, path, payload=None, token=""):
        status, raw = qgis_http(self.base + path, payload, token)
        if not 200 <= status < 300:
            message = {
                401: "Проверете данните за вход.",
                403: "Проверете правата за този метод.",
                422: "Проверете параметрите на заявката.",
                429: "Достигнат е лимитът за заявки или кредити.",
            }.get(status, "Заявката не е изпълнена.")
            raise HttpError(status, message)
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise AddressXError("AddressX върна невалиден JSON.") from None
        if not isinstance(result, dict) or result.get("status") != "OK" or "data" not in result:
            raise AddressXError("AddressX върна неуспешен или непълен отговор.")
        return result["data"]

    def authenticate(self):
        started = time.monotonic()
        try:
            data = self.request("/auth/token", {"username": self.user, "password": self.password})
        except HttpError as error:
            raise AddressXError(f"Входът в AddressX е неуспешен. {error}") from None
        access = data.get("accessToken") if isinstance(data, dict) else None
        if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", access):
            raise AddressXError("AddressX не върна валиден токен.")
        try:
            ttl = float(data.get("accessTokenExpiresIn", 0))
        except (TypeError, ValueError):
            ttl = 0
        self.token = access
        self.expires = started + max(0, ttl - 5) if math.isfinite(ttl) else 0

    def api(self, path, payload=None):
        for attempt in range(2):
            if not self.token or time.monotonic() >= self.expires:
                self.authenticate()
            try:
                return self.request(path, payload, self.token)
            except HttpError as error:
                if error.status != 401 or attempt:
                    raise
                self.token = ""

    def allowed(self, method):
        return method not in self.denied

    def call(self, method, path, payload=None):
        if not self.allowed(method):
            raise HttpError(403, f"Няма достъп до {method}.")
        try:
            return self.api(path, payload)
        except HttpError as error:
            if error.status == 403:
                self.denied.add(method)
            raise

    def preferred(self, methods, path_for, payload=None):
        for method in methods:
            try:
                return self.call(method, path_for(method), payload)
            except HttpError as error:
                if error.status != 403 or method == methods[-1]:
                    raise

    def suggest(self, query, actual, settlement):
        params = {"query": query, "actualOnly": "true" if actual else "false"}
        if settlement:
            params["settlement_code"] = settlement
        data = self.call(SUGGEST, SUGGEST + "?" + urlencode(params))
        if not isinstance(data, list):
            raise AddressXError("Неочакван формат на предложенията.")
        return [(str(item.get("datamapid", "")), str(item["address"]))
                for item in data if isinstance(item, dict) and item.get("address")
                and re.fullmatch(r"[0-9]{1,20}", str(item.get("datamapid", "")))]

    def details(self, address_id):
        if not re.fullmatch(r"[0-9]{1,20}", address_id):
            raise AddressXError("Въведете DataMap ID, съставен от цифри.")
        data = self.preferred(DETAIL_METHODS, lambda method: f"/addresses/{address_id}/{method}")
        if not isinstance(data, dict) or not data:
            raise AddressXError("Няма намерен адрес за този DataMap ID.")
        return data

    def nearest(self, x, y):
        point = coordinates({"x": x, "y": y})
        if point is None:
            raise AddressXError("Въведете валидни WGS 84 координати.")
        x, y = point
        data = self.call(NEAREST, f"/locations/x={x:.8f},y={y:.8f}/nearest-feature")
        if data is None or data == {}:
            return {}
        if not isinstance(data, dict):
            raise AddressXError("Неочакван отговор при обратно геокодиране.")
        return data

    def activity(self, period):
        if period not in ("current", "last"):
            raise ValueError("Невалиден отчетен период.")
        data = self.call(ACTIVITY, ACTIVITY + "?" + urlencode({"period": period}))
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise AddressXError("Неочакван формат на справката за кредити.")
        return data

    def validate(self, items, cancelled):
        deadline = time.monotonic() + 120
        if cancelled():
            raise Cancelled()
        data = self.preferred(BATCH_METHODS, lambda method: method, items)
        request_id = data.get("requestId") if isinstance(data, dict) else None
        delay = 1.0
        while isinstance(data, dict):
            if cancelled():
                raise Cancelled()
            status = data.get("status")
            if status == "completed" and isinstance(data.get("result"), list):
                return data["result"]
            if status not in ("in-queue", "in-progress") or not isinstance(request_id, str) or not request_id:
                raise AddressXError("Пакетът не е завършен успешно от AddressX.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AddressXError("Изтече времето за изчакване на пакета.")
            pause(min(delay, remaining), cancelled)
            data = self.call(BATCH_STATUS, BATCH_STATUS + "?" + urlencode({"requestId": request_id}))
            delay = min(delay * 1.5, 5)
        raise AddressXError("Неочакван отговор при пакетно геокодиране.")


def pause(seconds, cancelled):
    end = time.monotonic() + seconds
    while True:
        if cancelled():
            raise Cancelled()
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.1))


def coordinates(record):
    try:
        x, y = record["x"], record["y"]
        if isinstance(x, bool) or isinstance(y, bool):
            return None
        x, y = float(x), float(y)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if -180 <= x <= 180 and -90 <= y <= 90:
        return x, y
    return None


def geocode_batch(task, client, rows):
    """Preserve each source row and each candidate, including rows without geometry."""
    result = []
    error = ""
    pos = 0
    try:
        while pos < len(rows):
            start = time.monotonic()
            chunk = rows[pos:pos + BATCH_SIZE]
            pending = {key: address for key, address in chunk if address}
            grouped = {}
            if pending:
                items = [{"id": key, "address": address} for key, address in pending.items()]
                for candidate in client.validate(items, task.isCanceled):
                    if isinstance(candidate, dict) and str(candidate.get("id")) in pending and (
                        candidate.get("datamapid") or candidate.get("address_print") or
                        candidate.get("address_short") or coordinates(candidate) is not None
                    ):
                        grouped.setdefault(str(candidate["id"]), []).append(candidate)
            for key, address in chunk:
                candidates = grouped.get(key, [])
                if not candidates:
                    result.append((key, address, "NO_MATCH" if address else "EMPTY_ADDRESS", {}))
                for candidate in candidates:
                    geometry = coordinates(candidate)
                    result.append((key, address, "OK" if geometry else "NO_COORDINATES", candidate))
            pos += len(chunk)
            task.setProgress(pos * 100 / len(rows))
            if pending and pos < len(rows):
                pause(max(0, 2.05 - (time.monotonic() - start)), task.isCanceled)
    except Cancelled:
        error = "Обработката е прекратена."
    except AddressXError as exc:
        error = str(exc)
    if pos < len(rows):
        result.extend((key, address, "NOT_PROCESSED", {}) for key, address in rows[pos:])
    return result, error


def reverse_geocode_layer(task, client, rows):
    """Run nearest-feature for each valid point, preserving source row order."""
    result = []
    error = ""
    pos = 0
    next_request = 0.0

    def append(row, status, data=None):
        fid, xy, source = row
        record = dict(data or {})
        query = ""
        if xy is not None:
            record.update(input_x=xy[0], input_y=xy[1], coordinate_source=source)
            query = f"X={xy[0]:.8f}, Y={xy[1]:.8f}"
        result.append((fid, query, status, record))

    try:
        for pos, row in enumerate(rows):
            if task.isCanceled():
                raise Cancelled()
            _, xy, _ = row
            if xy is None:
                append(row, "NO_INPUT_COORDINATES")
            else:
                pause(max(0, next_request - time.monotonic()), task.isCanceled)
                next_request = time.monotonic() + 2.05
                data = client.nearest(*xy)
                status = "NO_MATCH" if not data else "OK" if coordinates(data) else "NO_COORDINATES"
                append(row, status, data)
            task.setProgress((pos + 1) * 100 / len(rows))
        pos = len(rows)
    except Cancelled:
        error = "Обработката е прекратена."
    except AddressXError as exc:
        error = str(exc)
    for row in rows[pos:]:
        append(row, "NO_INPUT_COORDINATES" if row[1] is None else "NOT_PROCESSED")
    return result, error
