"""Безопасное получение материалов по ссылке (ТЗ §3: проверка SSRF, запрет внутренних адресов).

Защита:
- только http/https и порты 80/443, без логина в URL;
- адрес проверяется В МОМЕНТ СОЕДИНЕНИЯ (собственный сетевой backend httpcore): имя разрешается,
  и если среди адресов есть непубличный (loopback, частная сеть, link-local, метаданные облака,
  multicast, зарезервированные) — соединение не устанавливается. Это закрывает и DNS rebinding;
- переадресации — вручную, не больше 3, каждая проходит ту же проверку;
- прокси из окружения не используются; ограничены время и размер ответа.
Закрытый доступ, капчи и ограничения платформ не обходятся: ошибка — это ошибка получения.
"""

import ipaddress
import socket
import time
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from threading import BoundedSemaphore, Thread
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

MAX_REDIRECTS = 3
_DNS_SLOTS = BoundedSemaphore(4)
USER_AGENT = "LichnostiBot/1.0 (internal research; respects robots and access limits)"


class FetchBlocked(Exception):
    """Адрес запрещён правилами безопасности."""


class FetchFailed(Exception):
    """Источник недоступен или ответил ошибкой — не доказательство отсутствия сведений."""


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    truncated: bool
    duration_ms: int
    redirects: list[str] = field(default_factory=list)


def _ip_allowed(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return a.is_global and not a.is_multicast


def check_url(url: str) -> tuple[str, int]:
    """Синтаксическая проверка URL. Возвращает (host, port)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError as e:
        raise FetchBlocked("Некорректная ссылка") from e
    if parts.scheme not in ("http", "https"):
        raise FetchBlocked("Разрешены только ссылки http:// и https://")
    if not parts.hostname:
        raise FetchBlocked("В ссылке нет адреса сайта")
    if parts.username or parts.password:
        raise FetchBlocked("Ссылки с логином и паролем не принимаются")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as e:
        raise FetchBlocked("Некорректный порт") from e
    if port not in (80, 443):
        raise FetchBlocked("Разрешены только стандартные порты 80 и 443")
    host = parts.hostname
    # Литеральный IP проверяем сразу, имя — при соединении.
    try:
        ipaddress.ip_address(host)
        if not _ip_allowed(host):
            raise FetchBlocked("Внутренние и служебные адреса запрещены")
    except ValueError:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise FetchBlocked("Внутренние и служебные адреса запрещены") from None
    return host, port


def resolve_public_all(host: str, port: int) -> list[str]:
    """Все адреса имени (сначала IPv4); если хоть один непубличный — запрет."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise FetchFailed(f"Не удалось найти адрес сайта: {host}") from e
    ips = list(dict.fromkeys(str(i[4][0]) for i in infos))
    if not ips:
        raise FetchFailed(f"Не удалось найти адрес сайта: {host}")
    if any(not _ip_allowed(ip) for ip in ips):
        raise FetchBlocked("Адрес сайта указывает во внутреннюю сеть — запрещено")
    # Сервер может не иметь IPv6 (контейнер) — IPv4 пробуем первым.
    return sorted(ips, key=lambda ip: ipaddress.ip_address(ip).version)


def resolve_public(host: str, port: int) -> str:
    return resolve_public_all(host, port)[0]


def _remaining(deadline: float, timeout: float | None = None) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise FetchFailed("Источник не ответил вовремя")
    return left if timeout is None else min(left, timeout)


def _resolve_with_deadline(host: str, port: int, deadline: float) -> list[str]:
    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise FetchFailed("Источник не ответил вовремя")
    result: Future[list[str]] = Future()

    def resolve() -> None:
        try:
            result.set_result(resolve_public_all(host, port))
        except Exception as exc:  # noqa: BLE001 — forward the resolver failure to the caller
            result.set_exception(exc)
        finally:
            _DNS_SLOTS.release()

    try:
        Thread(target=resolve, daemon=True).start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise
    try:
        return result.result(timeout=_remaining(deadline))
    except TimeoutError:
        raise FetchFailed("Источник не ответил вовремя") from None


class _DeadlineStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream, deadline: float) -> None:
        self.stream, self.deadline = stream, deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self.stream.read(max_bytes, _remaining(self.deadline, timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.stream.write(buffer, _remaining(self.deadline, timeout))

    def close(self) -> None:
        self.stream.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):  # type: ignore[no-untyped-def]
        return _DeadlineStream(
            self.stream.start_tls(ssl_context, server_hostname, _remaining(self.deadline, timeout)),
            self.deadline,
        )

    def get_extra_info(self, info: str):  # type: ignore[no-untyped-def]
        return self.stream.get_extra_info(info)


class _SafeBackend(httpcore.SyncBackend):
    def __init__(self, deadline: float) -> None:
        self.deadline = deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):  # type: ignore[no-untyped-def]
        last: Exception | None = None
        for ip in _resolve_with_deadline(host, port, self.deadline):
            try:
                stream = super().connect_tcp(
                    ip, port, _remaining(self.deadline, timeout), local_address, socket_options
                )
                return _DeadlineStream(stream, self.deadline)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        assert last is not None
        raise last


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, response: httpcore.Response) -> None:
        self.response = response

    def __iter__(self) -> Iterator[bytes]:
        yield from self.response.iter_stream()

    def close(self) -> None:
        self.response.close()


class _Transport(httpx.BaseTransport):
    def __init__(self, deadline: float) -> None:
        self.pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_SafeBackend(deadline),
            retries=0,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        response = self.pool.handle_request(
            httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=url.raw_scheme,
                    host=url.raw_host,
                    port=url.port,
                    target=url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            )
        )
        return httpx.Response(
            response.status,
            headers=response.headers,
            extensions=response.extensions,
            stream=_ResponseStream(response),
        )

    def close(self) -> None:
        self.pool.close()


def _client(deadline: float) -> httpx.Client:
    return httpx.Client(
        transport=_Transport(deadline),
        timeout=_remaining(deadline),
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "gzip, identity"},
    )


def _read_body(response: httpx.Response, max_bytes: int, deadline: float) -> tuple[bytes, bool]:
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("identity", "gzip"):
        raise FetchFailed("Источник вернул неподдерживаемое кодирование")
    decoder = zlib.decompressobj(wbits=31) if encoding == "gzip" else None
    wire_bytes = 0
    body = bytearray()
    for chunk in response.iter_raw():
        _remaining(deadline)
        wire_left = max_bytes - wire_bytes
        incoming = chunk[:wire_left]
        output_left = max_bytes - len(body)
        try:
            decoded = decoder.decompress(incoming, output_left + 1) if decoder else incoming
        except zlib.error as exc:
            raise FetchFailed("Источник вернул повреждённый сжатый ответ") from exc
        body.extend(decoded[:output_left])
        if len(chunk) > wire_left or len(decoded) > output_left:
            return bytes(body), True
        if decoder is not None and decoder.unused_data:
            raise FetchFailed("После сжатого тела ответа получены лишние данные")
        wire_bytes += len(chunk)
    if decoder is not None and not decoder.eof:
        raise FetchFailed("Источник не завершил сжатый ответ")
    return bytes(body), False


_override: Callable[[str, int], FetchResult] | None = None


def set_fetch_override(fn: Callable[[str, int], FetchResult] | None) -> None:
    """Для тестов: подмена сетевого получения (проверка URL выполняется всё равно)."""
    global _override
    _override = fn


def fetch(url: str, max_bytes: int = 10 * 1024 * 1024, timeout: float = 15.0) -> FetchResult:
    check_url(url)
    if _override is not None:
        return _override(url, max_bytes)
    started = time.monotonic()
    deadline = started + timeout
    current = url.strip()
    redirects: list[str] = []
    try:
        with _client(deadline) as client:
            for _ in range(MAX_REDIRECTS + 1):
                check_url(current)
                _remaining(deadline)
                with client.stream("GET", current) as r:
                    if r.is_redirect and "location" in r.headers:
                        current = urljoin(current, r.headers["location"])
                        redirects.append(current)
                        continue
                    if r.status_code >= 400:
                        raise FetchFailed(f"Источник ответил ошибкой {r.status_code}")
                    body, truncated = _read_body(r, max_bytes, deadline)
                    return FetchResult(
                        url=url,
                        final_url=current,
                        status=r.status_code,
                        content_type=r.headers.get("content-type", "")
                        .split(";")[0]
                        .strip()
                        .lower(),
                        body=body,
                        truncated=truncated,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        redirects=redirects,
                    )
            raise FetchFailed("Слишком много переадресаций")
    except (FetchBlocked, FetchFailed):
        raise
    except (httpx.TimeoutException, httpcore.TimeoutException) as e:
        raise FetchFailed("Источник не ответил вовремя") from e
    except (httpx.HTTPError, httpcore.NetworkError, httpcore.ProtocolError) as e:
        cause = e.__cause__ or e.__context__
        if isinstance(cause, FetchBlocked):
            raise cause from None
        raise FetchFailed(f"Ошибка соединения: {type(e).__name__}") from e
