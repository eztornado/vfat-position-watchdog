#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vfat-rebalance — automatización de escritorio para rebalancear posiciones vfat
==============================================================================

Cuando vfat_watchdog detecta una posición fuera de rango, este módulo toma el
control del escritorio (GNOME Wayland) para rebalancearla desde Helium Browser:

  1. Captura la pantalla (portal XDG, sin interacción) y la analiza con un
     modelo de visión (endpoint compatible con OpenAI, p. ej. Ollama).
  2. Localiza la posición fuera de rango en https://vfat.io/positions, expande
     su fila y pulsa el botón de rebalanceo (icono de balanza).
  3. Lee el modal informativo de slippage y confirma la operación en vfat.
  4. Espera el popup de la extensión Zerion y pulsa "Confirm".

Diseñado para ser 100% autónomo pero conservador: cada paso se decide por
visión sobre capturas reales, se audita en disco y los clics se restringen a
los elementos del flujo de rebalanceo.

Dependencias (opcional en el demonio): python-dbus + gi(Atspi) del sistema.
Si no están, vfat_watchdog sigue funcionando sin la característica.

TODO el módulo usa solo stdlib + los módulos del sistema indicados.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("vfat-rebalance")

VISION_TIMEOUT = 300.0          # el modelo puede tardar (CPU/carga on-demand)
VISION_ATTEMPTS = 2
SCREENSHOT_TIMEOUT = 20.0


class DesktopError(Exception):
    """Fallo capturando la pantalla o inyectando entrada."""


class VisionError(Exception):
    """Fallo hablando con el modelo de visión o parseando su respuesta."""


class CdpError(Exception):
    """Fallo hablando con el navegador por DevTools Protocol (CDP)."""


# --------------------------------------------------------------------------
# Captura de pantalla (portal XDG; respaldo: binario gnome-screenshot)
# --------------------------------------------------------------------------

class DesktopControl:
    """Capturas de pantalla y entrada sintética de ratón/teclado.

    Coordenadas globales de pantalla (esquina superior-izquierda del monitor
    principal). La captura del portal incluye todos los monitores de una pieza,
    así que las coordenadas que devuelve la visión se usan tal cual.
    """

    def __init__(self) -> None:
        self._dbus_glib_ready = False
        try:
            from dbus.mainloop.glib import DBusGMainLoop  # type: ignore
            DBusGMainLoop(set_as_default=True)
            self._dbus_glib_ready = True
        except Exception as err:
            log.debug("dbus-glib no disponible (%s); captura vía portal desactivada", err)
        self._bus = None

    # -- captura ------------------------------------------------------------

    def screenshot(self) -> Tuple[bytes, str]:
        """Devuelve (png_bytes, origen) de la pantalla completa."""
        try:
            return self._screenshot_portal()
        except Exception as err:
            log.debug("Captura por portal falló: %s; probando gnome-screenshot…", err)
        return self._screenshot_binary()

    def _screenshot_portal(self) -> Tuple[bytes, str]:
        import dbus  # type: ignore
        from gi.repository import GLib  # type: ignore

        if not self._dbus_glib_ready:
            raise DesktopError("dbus-glib no disponible")
        if self._bus is None:
            self._bus = dbus.SessionBus()
        bus = self._bus
        portal = dbus.Interface(
            bus.get_object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"),
            "org.freedesktop.portal.Screenshot",
        )

        token = f"vfatwd{int(time.time() * 1000) % 10**9}"
        sender = bus.get_unique_name().lstrip(":").replace(".", "_")
        handle = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        options = {
            "handle_token": dbus.String(token),
            "interactive": dbus.Boolean(False),
        }

        loop = GLib.MainLoop()
        result: Dict[str, Any] = {}

        def on_response(*args: Any) -> None:
            # La firma oficial es (u a{sv}); algunas versiones traen la URI
            # en la segunda posición. Cubrimos ambas formas.
            uri = None
            for payload in args[1:]:
                try:
                    for key, value in dict(payload).items():
                        if str(key).lower() == "uri":
                            uri = str(value)
                except (TypeError, ValueError):
                    continue
            result["uri"] = uri
            loop.quit()

        receiver = bus.add_signal_receiver(
            on_response, signal_name="Response",
            dbus_interface="org.freedesktop.portal.Request", path=handle,
        )
        try:
            portal.Screenshot("", dbus.Dictionary(options, signature="sv"))
            GLib.timeout_add_seconds(int(SCREENSHOT_TIMEOUT), loop.quit)
            loop.run()
        finally:
            try:
                receiver.remove()
            except Exception:
                pass

        uri = result.get("uri")
        if not uri:
            raise DesktopError("El portal no devolvió URI de captura")
        path = urllib.parse.unquote(urllib.parse.urlparse(uri).path)
        with open(path, "rb") as fh:
            return fh.read(), path

    def _screenshot_binary(self) -> Tuple[bytes, str]:
        import subprocess
        import tempfile
        fd, path = tempfile.mkstemp(prefix="vfatwd-shot-", suffix=".png")
        os.close(fd)
        try:
            proc = subprocess.run(
                ["gnome-screenshot", "-f", path], capture_output=True, timeout=SCREENSHOT_TIMEOUT)
            if proc.returncode != 0 or not os.path.getsize(path):
                raise DesktopError(f"gnome-screenshot falló: {proc.stderr[:200]}")
            with open(path, "rb") as fh:
                return fh.read(), path
        except FileNotFoundError as err:
            raise DesktopError(
                "Ni el portal XDG ni gnome-screenshot están disponibles para capturar la pantalla") from err

    # -- entrada: ratón ------------------------------------------------------

    @staticmethod
    def _atspi():
        import gi  # type: ignore
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # type: ignore
        return Atspi

    def move_mouse(self, x: int, y: int) -> None:
        atspi = self._atspi()
        atspi.generate_mouse_event(int(x), int(y), "abs")
        time.sleep(0.15)

    def click(self, x: int, y: int, double: bool = False) -> None:
        """Click izquierdo en coordenadas globales (con foco por posición)."""
        self.move_mouse(x, y)
        atspi = self._atspi()
        kind = "b1d" if double else "b1c"
        atspi.generate_mouse_event(int(x), int(y), kind)
        time.sleep(0.6 if double else 0.45)

    def scroll(self, x: int, y: int, direction: str = "down", ticks: int = 3) -> None:
        """Rueda del ratón vía botones 4/5; se ignora si el compositor no la
        sintetiza (el flujo funciona sin scroll)."""
        self.move_mouse(x, y)
        atspi = self._atspi()
        kind = "b4c" if direction == "up" else "b5c"
        for _ in range(max(1, int(ticks))):
            atspi.generate_mouse_event(int(x), int(y), kind)
            time.sleep(0.12)
        time.sleep(0.4)

    # -- entrada: teclado ----------------------------------------------------

    _KEYS = {
        "return": "Return", "enter": "Return", "escape": "Escape", "esc": "Escape",
        "tab": "Tab", "ctrl_l": "Control_L", "alt_l": "Alt_L", "shift_l": "Shift_L",
        "space": "space", "backspace": "BackSpace", "delete": "Delete",
        "page_up": "Page_Up", "page_down": "Page_Down", "home": "Home", "end": "End",
    }

    def press_key(self, keysym: str) -> None:
        """Pulsa y suelta una tecla por nombre de keysym X (p. ej. 'Return')."""
        atspi = self._atspi()
        name = self._KEYS.get(keysym.lower(), keysym)
        # KEY_SYM: el servidor sintetiza press+release del keysym indicado
        atspi.generate_keyboard_event(0, name, 3)
        time.sleep(0.2)

    def hotkey(self, modifiers: List[str], key: str) -> None:
        """Atajo compuesto, p. ej. hotkey(['Control_L'], 'l') = Ctrl+L."""
        atspi = self._atspi()
        for mod in modifiers:
            atspi.generate_keyboard_event(0, self._KEYS.get(mod.lower(), mod), 3)
            time.sleep(0.05)
        self.press_key(key)
        # los modificadores con KEY_SYM ya se soltaron solos; refuerzo por si acaso
        for mod in modifiers:
            try:
                atspi.generate_keyboard_event(0, self._KEYS.get(mod.lower(), mod), 1)
            except Exception:
                pass
        time.sleep(0.3)

    def type_text(self, text: str, interval: float = 0.06) -> None:
        for char in text:
            atspi = self._atspi()
            keysym = char if char.isalnum() else _char_keysym(char)
            if not keysym:
                continue
            atspi.generate_keyboard_event(0, keysym, 3)
            time.sleep(interval)
        time.sleep(0.3)


def _char_keysym(char: str) -> Optional[str]:
    """Nombre de keysym aproximado para caracteres imprimibles comunes."""
    specials = {
        ".": "period", ",": "comma", "/": "slash", "-": "minus", "_": "underscore",
        ":": "colon", ";": "semicolon", "?": "question",
    }
    if char in specials:
        return specials[char]
    if char.isalnum():
        return char if char.islower() or char.isdigit() else char.upper()
    return None


# --------------------------------------------------------------------------
# Cliente de visión (endpoint compatible con OpenAI; sirve para Ollama)
# --------------------------------------------------------------------------

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def extract_json(text: str) -> Dict[str, Any]:
    """Extrae el primer objeto JSON de una respuesta (tolera code fences)."""
    text = text.strip()
    candidates = [text]
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        candidates.insert(0, fence.group(1))
    for candidate in candidates:
        match = _JSON_RE.search(candidate)
        if not match:
            continue
        raw = match.group(0)
        for attempt in (raw, raw.replace("\n", " ")):
            try:
                data = json.loads(attempt)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                continue
    raise VisionError(f"El modelo no devolvió JSON reconocible: {text[:300]!r}")


class VisionClient:
    """Cliente mínimo de chat-completions con imagen (urllib, stdlib)."""

    def __init__(self, url: str, model: str, api_key: Optional[str] = None,
                 timeout: float = VISION_TIMEOUT):
        # se acepta base con cualquier versión (/v1, /v4, ...) o la URL completa
        base = url.rstrip("/")
        if base.endswith("/chat/completions"):
            self.url = base
        else:
            self.url = base + "/chat/completions"
        self.model = model
        self.api_key = (api_key or "").strip() or None
        self.timeout = timeout

    def analyze(self, png_bytes: bytes, prompt: str, max_tokens: int = 500,
                temperature: float = 0.1) -> Dict[str, Any]:
        """Envía captura + prompt; devuelve el JSON de acción que responde el modelo."""
        image_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode()
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        last_error: Optional[Exception] = None
        for attempt in range(1, VISION_ATTEMPTS + 1):
            data = json.dumps(payload).encode()
            request = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    body = json.load(response)
                content = body["choices"][0]["message"]["content"]
                if isinstance(content, list):  # algunos backends devuelven partes
                    content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
                return extract_json(str(content))
            except urllib.error.HTTPError as err:
                detail = ""
                try:
                    detail = err.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                last_error = VisionError(f"HTTP {err.code} del modelo de visión: {detail or err.reason}")
                if err.code in (408, 429, 500, 502, 503, 504) and attempt < VISION_ATTEMPTS:
                    time.sleep(3 * attempt)
                    continue
                raise last_error from err
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                last_error = VisionError(f"Error de red con el modelo de visión: {err}")
                if attempt < VISION_ATTEMPTS:
                    time.sleep(3 * attempt)
                    continue
                raise last_error from err
            except VisionError as err:
                # respuesta sin JSON: reintentar una vez con temperature baja no ayuda
                raise err
        raise last_error or VisionError("Error desconocido llamando al modelo de visión")


# --------------------------------------------------------------------------
# Flujo de rebalanceo guiado por visión
# --------------------------------------------------------------------------

ACTION_KEYS = {"action", "x", "y", "note", "phase", "text", "summary"}


_SLIPPAGE_RE = re.compile(r"Slippage\D{0,30}?([0-9]+(?:[.,][0-9]+)?)\s*%", re.IGNORECASE)


def _parse_slippage(dialog_text: str) -> Optional[float]:
    """Extrae el % de slippage del texto del diálogo de vfat ('Slippage 0.5%')."""
    match = _SLIPPAGE_RE.search(dialog_text or "")
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", "."))
    except ValueError:
        return None

SYSTEM_RULES = """Eres el operador de visión de un automatizador de escritorio Linux (GNOME Wayland).
La imagen es una captura de TODA la pantalla, que puede tener UNO o VARIOS monitores lado a lado
(el número varía entre sesiones; no lo des por hecho). El navegador Helium con vfat.io suele
ocupar uno de los monitores. Coordenadas: origen arriba-izquierda de la captura completa, en
píxeles, recorriendo los monitores de izquierda a derecha. La captura lleva SOBREIMPRESA una
rejilla con etiquetas de coordenadas "x,y" cada 200 px: úsala para leer las coordenadas con
precisión (interpola entre líneas; no redondees a múltiplos de 200).

OBJETIVO: rebalancear la posición de liquidez indicada en vfat.io y confirmar la transacción en la
extensión Zerion del navegador.

LAYOUT DE vfat.io/positions: es una TABLA de filas; cada fila ocupa una franja horizontal con el
nombre del par (p. ej. "CL200-USDC/BLUECHIP") a la IZQUIERDA y, al borde derecho de la fila, un
grupo de iconos de acción pequeños (cuadrados). Cada fila tiene en su extremo izquierdo una flecha
">" para expandir/contraer el detalle. Cuando una posición está fuera de rango su franja de rango
aparece en ROJO. El botón de rebalanceo es un pequeño icono de BALANZA dentro del grupo de iconos
de la fila objetivo (equivale al aria-label "Rebalance <par>"); normalmente NO hace falta expandir
la fila para verlo. El modal/panel de rebalanceo de vfat abre sobre la página con un botón
"Confirm"/"Confirmar" y muestra el slippage. El popup de Zerion es una mini-ventana flotante del
navegador (normalmente cerca de la esquina superior derecha) con su propio botón "Confirm".

REGLAS ESTRICTAS:
1. Solo puedes pulsar elementos del flujo de rebalanceo de esa posición:
   - la flecha de expansión (>) de la fila de la posición si hiciera falta,
   - el botón de rebalanceo (icono de balanza) de ESA fila,
   - botones de confirmación/continuar dentro del modal o panel de rebalanceo de vfat (incluido
     aceptar el slippage mostrado),
   - el botón "Confirm" (o equivalente) del popup de la wallet Zerion,
   - si el navegador con vfat.io no es visible o está detrás de otra ventana, pulsa su barra de
     título o zona de pestañas para traerlo al frente,
   - botones "Close"/cruz para cerrar popups ya gestionados, y scroll si el elemento no es visible.
2. PROHIBIDO pulsar cualquier otra cosa: Withdraw, Harvest, Compound, Increase, Swap/Bridge,
   ajustes, URL, otras posiciones, etc.
3. Actúa paso a paso: cada respuesta ejecuta UNA acción y espera la siguiente captura.
4. NO ALUCINES: si en la captura NO hay modal ni popup, NO puedes "pulsar Confirm" ni reportar
   "Processing transaction" ni éxito alguno. Describe SOLO lo que se ve. Antes de un click el
   elemento debe estar VISIBLE en la captura actual; el campo "evidence" debe citar el texto o
   icono EXACTO que ves (p. ej. "icono balanza en la fila CL200-USDC/BLUECHIP").
5. Si la pantalla no muestra lo que necesitas todavía, usa action "wait" (por ejemplo mientras la
   wallet abre el popup o la transacción se envía) o "scroll".
6. Cuando el popup de Zerion se haya cerrado tras su Confirm y la operación esté enviada, responde
   action "done" (aunque la fila tarde en refrescar). Si algo se queda atascado o ves algo
   inesperado/peligroso, responde "fail".

Responde SOLO un objeto JSON:
{"action": "click"|"wait"|"scroll"|"done"|"fail",
 "x": <pixel int, obligatorio en click y scroll>, "y": <pixel int, ídem>,
 "phase": "focus"|"expand_row"|"rebalance_button"|"confirm_vfat"|"confirm_wallet"|"verify",
 "evidence": "<texto o icono EXACTO visible en la captura que justifica el click>",
 "text": "<texto relevante leído en pantalla, p. ej. slippage o estado de la tx>",
 "note": "<una frase con lo que viste y por qué eliges esta acción>"}
"""


@dataclass
class FlowStep:
    index: int
    action: str
    x: Optional[int]
    y: Optional[int]
    phase: str
    note: str
    text: str
    screenshot_path: Optional[str] = None
    evidence: str = ""
    verified: bool = False
    rejected: bool = False

    def describe(self) -> str:
        coords = f" ({self.x},{self.y})" if self.x is not None and self.y is not None else ""
        return (f"paso {self.index}: {self.action}{coords} · fase={self.phase} · "
                f"{self.note}{' · «' + self.text + '»' if self.text else ''}")


@dataclass
class RebalanceResult:
    success: bool
    reason: str
    steps: List[FlowStep] = field(default_factory=list)
    pair: str = ""
    position_key: str = ""

    def summary(self) -> str:
        lines = [f"{'✔' if self.success else '✘'} {self.pair or 'posición'}: {self.reason}"]
        for step in self.steps:
            lines.append(f"  • {step.describe()}")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# Ayudas de imagen: rejilla de coordenadas (ImageMagick) y detección de cambios
# --------------------------------------------------------------------------

_GRID_STEP = 200


def _im_binary() -> Optional[str]:
    for name in ("magick", "convert"):
        path = shutil.which(name)
        if path:
            return path
    return None


def _with_grid(png_bytes: bytes, im: str) -> Optional[bytes]:
    """Sobreimpone una rejilla con etiquetas "x,y" cada 200 px (si ImageMagick está)."""
    tmp_in = tmp_out = None
    try:
        fd, tmp_in = tempfile.mkstemp(prefix="vfatwd-grid-in-", suffix=".png")
        os.close(fd)
        with open(tmp_in, "wb") as fh:
            fh.write(png_bytes)
        dims = subprocess.run([im, "identify", "-format", "%w %h", tmp_in],
                              capture_output=True, text=True, timeout=30)
        if dims.returncode != 0:
            return None
        width, height = (int(x) for x in dims.stdout.split()[:2])
        draw = []
        # líneas verticales con etiquetas arriba; horizontales con etiquetas a la izquierda
        for x in range(0, width, _GRID_STEP):
            draw.append(f'line {x},0 {x},{height}')
            for y in range(0, height, _GRID_STEP):
                draw.append(f'text {x + 4},{y + 22} "{x},{y}"')
        for y in range(0, height, _GRID_STEP):
            draw.append(f'line 0,{y} {width},{y}')
        tmp_out = tmp_in + ".grid.png"
        proc = subprocess.run(
            [im, tmp_in,
             "-stroke", "rgba(0,255,0,0.55)", "-strokewidth", "1", "-fill", "none",
             "-draw", " ".join(d for d in draw if d.startswith("line")),
             "-stroke", "none", "-fill", "rgba(255,255,0,0.85)", "-pointsize", "18",
             "-draw", " ".join(d for d in draw if d.startswith("text")),
             tmp_out],
            capture_output=True, timeout=60)
        if proc.returncode != 0 or not os.path.exists(tmp_out):
            return None
        with open(tmp_out, "rb") as fh:
            return fh.read()
    except Exception as err:  # pragma: no cover - dependencia opcional
        log.debug("Rejilla no disponible (%s); se usa la captura sin rejilla", err)
        return None
    finally:
        for path in (tmp_in, tmp_out):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _pixel_diff_count(im: str, png_a: bytes, png_b: bytes) -> Optional[int]:
    """Número de píxeles distintos entre dos capturas (None si no se puede)."""
    fa = fb = None
    try:
        fd, fa = tempfile.mkstemp(prefix="vfatwd-diff-a-", suffix=".png")
        os.close(fd)
        fd, fb = tempfile.mkstemp(prefix="vfatwd-diff-b-", suffix=".png")
        os.close(fd)
        with open(fa, "wb") as fh:
            fh.write(png_a)
        with open(fb, "wb") as fh:
            fh.write(png_b)
        proc = subprocess.run([im, "compare", "-metric", "AE", fa, fb, "null:"],
                              capture_output=True, text=True, timeout=60)
        metric = (proc.stderr or "").strip().split(",")[0]
        return int(metric)
    except Exception:
        return None
    finally:
        for path in (fa, fb):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


# --------------------------------------------------------------------------
# Cliente CDP (Chrome DevTools Protocol) — localización determinista por DOM
# --------------------------------------------------------------------------

class _WebSocket:
    """Cliente WebSocket mínimo (RFC 6455) sobre socket, solo stdlib."""

    def __init__(self, url: str, timeout: float = 30.0):
        match = re.match(r"ws://([^:/]+):(\d+)(/.*)", url)
        if not match:
            raise CdpError(f"URL WebSocket no reconocida: {url}")
        host, port, path = match.group(1), int(match.group(2)), match.group(3)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(request.encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("handshake WebSocket sin respuesta")
            data += chunk
        head, rest = data.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n")[0]
        if b"101" not in status:
            raise CdpError(f"handshake WebSocket rechazado: {status[:120]!r}")
        self._buf = rest

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise CdpError("WebSocket cerrado por el servidor")
            self._buf += chunk
        out, self._buf = self._buf[:count], self._buf[count:]
        return out

    def _recv_frame(self) -> Tuple[bool, int, bytes]:
        first, second = self._recv_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        payload = self._recv_exact(length)
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode())

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", size)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", size)
        mask = os.urandom(4)
        header += mask
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + data)

    def recv_message(self) -> str:
        fragments: List[bytes] = []
        while True:
            fin, opcode, payload = self._recv_frame()
            if opcode == 0x9:            # ping → pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0x8:
                raise CdpError("WebSocket cerrado por el servidor")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class CdpClient:
    """Cliente CDP mínimo: targets por HTTP + comandos por WebSocket (stdlib)."""

    def __init__(self, port: int = 9222, timeout: float = 30.0):
        self.port = int(port)
        self.timeout = timeout
        self._ws: Optional[_WebSocket] = None
        self._ws_url: Optional[str] = None
        self._next_id = 0

    # -- HTTP ----------------------------------------------------------------

    def _http_json(self, path: str, method: str = "GET") -> Any:
        url = f"http://127.0.0.1:{self.port}{path}"
        request = urllib.request.Request(url, method=method)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.load(response)

    def version(self) -> Optional[Dict[str, Any]]:
        try:
            return self._http_json("/json/version")
        except (OSError, ValueError, urllib.error.URLError):
            return None

    def targets(self) -> List[Dict[str, Any]]:
        try:
            return self._http_json("/json")
        except (OSError, ValueError, urllib.error.URLError):
            return []

    def open_target(self, url: str) -> bool:
        try:
            self._http_json(f"/json/new?{url}", method="PUT")
            return True
        except (OSError, ValueError, urllib.error.URLError) as err:
            log.debug("open_target falló: %s", err)
            return False

    # -- sesión --------------------------------------------------------------

    def attach(self, ws_url: str) -> None:
        if self._ws_url == ws_url and self._ws is not None:
            return
        if self._ws is not None:
            self._ws.close()
        self._ws = _WebSocket(ws_url, timeout=self.timeout)
        self._ws_url = ws_url
        self._next_id = 0

    def detach(self) -> None:
        if self._ws is not None:
            self._ws.close()
        self._ws = None
        self._ws_url = None

    def call(self, method: str, params: Optional[Dict[str, Any]] = None,
             timeout: Optional[float] = None) -> Any:
        if self._ws is None:
            raise CdpError("no hay sesión CDP adjunta")
        self._next_id += 1
        call_id = self._next_id
        self._ws.send_text(json.dumps({"id": call_id, "method": method,
                                       "params": params or {}}))
        deadline = time.time() + (timeout or self.timeout)
        self.sock_timeout = deadline
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise CdpError(f"timeout esperando respuesta de {method}")
            self._ws.sock.settimeout(remaining)
            message = json.loads(self._ws.recv_message())
            if message.get("id") == call_id:
                if "error" in message:
                    raise CdpError(f"{method}: {message['error']}")
                return message.get("result") or {}

    def evaluate(self, expression: str, timeout: Optional[float] = None) -> Any:
        result = self.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
            "awaitPromise": False,
        }, timeout=timeout)
        value = result.get("result", {}).get("value")
        if result.get("exceptionDetails"):
            raise CdpError(f"evaluación JS falló: {result['exceptionDetails']}")
        return value


# --------------------------------------------------------------------------
# Helium con CDP: garantizar un navegador controlable
# --------------------------------------------------------------------------

def _helium_binary() -> str:
    for path in ("/opt/helium-browser-bin/helium", shutil.which("helium-browser") or ""):
        if path and os.path.exists(path):
            return path
    return "helium-browser"


def ensure_cdp_helium(port: int, start_url: str = "https://vfat.io/positions",
                      timeout_s: float = 60.0) -> bool:
    """Adjunta el flujo a una instancia de Helium YA ABIERTA por el usuario.

    NO se reinicia nunca el navegador si está corriendo: la wallet (Zerion) no
    conserva su sesión al reabrir el proceso, así que matarlo dejaría el flujo
    inutilizable. Si está corriendo sin CDP se avisa para que el usuario lo abra
    con el flag (el lanzador .desktop incluido en el repo ya lo lleva).
    Si no está corriendo, se lanza con el flag (mejor esfuerzo; la wallet puede
    requerir que el usuario la desbloquee).
    """
    cdp = CdpClient(port=port, timeout=3.0)
    if cdp.version() is not None:
        return True

    running = subprocess.run(["pgrep", "-f", "helium-browser-bin/helium"],
                             capture_output=True, timeout=5)
    if running.returncode == 0:
        log.warning("Helium está corriendo pero SIN CDP en el puerto %d: NO se reinicia "
                    "(la wallet perdería la sesión). Ciérralo tú y ábrelo desde el "
                    "lanzador, que ya incluye --remote-debugging-port=%d.", port, port)
        return False

    log.info("Helium no está corriendo: lanzándolo con CDP en el puerto %d…", port)
    try:
        subprocess.Popen(
            [_helium_binary(), f"--remote-debugging-port={port}", "--start-maximized", start_url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as err:
        log.error("No se pudo lanzar Helium: %s", err)
        return False

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(2.0)
        if cdp.version() is not None:
            log.info("Helium con CDP disponible en el puerto %d ✔", port)
            time.sleep(3.0)  # margen para que cargue la página
            return True
    log.error("El CDP de Helium no respondió tras %.0f s", timeout_s)
    return False


# --- helpers JS reutilizables -----------------------------------------------

_JS_RECT = """
(() => {{
  const sel = {sel};
  const el = document.querySelector(sel);
  if (!el) return {{found: false}};
  el.scrollIntoView({{block: 'center', behavior: 'instant'}});
  const r = el.getBoundingClientRect();
  return {{found: true, x: r.x + r.width / 2, y: r.y + r.height / 2,
          label: el.getAttribute('aria-label') || el.innerText || ''}};
}})()
"""

_JS_CONFIRM_IN_DIALOG = """
(() => {
  const dlg = document.querySelector('[role="dialog"], [aria-modal="true"]');
  if (!dlg) return {found: false, dialog: false};
  const buttons = [...dlg.querySelectorAll('button, [role="button"]')];
  for (const b of buttons) {
    const r = b.getBoundingClientRect();
    const style = getComputedStyle(b);
    if (r.width <= 0 || r.height <= 0 || style.visibility === 'hidden' || style.display === 'none')
      continue;
    const text = (b.innerText || b.getAttribute('aria-label') || '').trim();
    if (/confirm|confirmar|rebalance/i.test(text)) {
      return {found: true, dialog: true, x: r.x + r.width / 2, y: r.y + r.height / 2,
              text: text.slice(0, 80), dialogText: (dlg.innerText || '').slice(0, 600)};
    }
  }
  return {found: false, dialog: true,
          dialogText: (dlg.innerText || '').slice(0, 600)};
})()
"""


_JS_WALLET_STATE = """
(() => {
  const btns = [...document.querySelectorAll('button, [role="button"]')];
  for (const b of btns) {
    const r = b.getBoundingClientRect();
    const st = getComputedStyle(b);
    if (r.width <= 0 || r.height <= 0 || st.visibility === 'hidden' || st.display === 'none')
      continue;
    const t = (b.innerText || b.getAttribute('aria-label') || '').trim();
    if (/confirm|confirmar|approve|sign|firmar/i.test(t))
      return {found: true, x: r.x + r.width / 2, y: r.y + r.height / 2, text: t.slice(0, 80)};
  }
  const pw = document.querySelector('input[type="password"]');
  if (pw)
    return {found: false, locked: true, text: (document.body && document.body.innerText || '').slice(0, 400)};
  return {found: false, text: (document.body && document.body.innerText || '').slice(0, 400)};
})()
"""


def _cdp_click(cdp: "CdpClient", x: int, y: int) -> None:
    """Click de confianza dentro de la pestaña/target vía CDP (no mueve el ratón)."""
    for kind, button, clicks in (("mouseMoved", "none", 0),
                                 ("mousePressed", "left", 1),
                                 ("mouseReleased", "left", 1)):
        cdp.call("Input.dispatchMouseEvent", {
            "type": kind, "x": x, "y": y, "button": button,
            "clickCount": clicks, "pointerType": "mouse",
        })
        time.sleep(0.1)


class RebalanceFlow:
    """Bucle agente: captura → visión → acción → repetir, con auditoría en disco.

    Barras anti-alucinación:
      * cada captura lleva sobreimpresa una rejilla de coordenadas (si hay ImageMagick);
      * los clicks críticos (botón rebalanceo, Confirm de vfat, Confirm de Zerion) se
        VERIFICAN con una segunda llamada de visión estricta ("¿se ve X? ¿dónde?");
      * tras cada click se mide si la pantalla cambió y el modelo recibe ese resultado;
      * "done" solo se acepta si antes se ejecutó (y verificó) el Confirm de la wallet.
    """

    CRITICAL_PHASES = {"rebalance_button", "confirm_vfat", "confirm_wallet"}
    _DIFF_THRESHOLD = 2500  # px distintos para considerar que la pantalla cambió

    def __init__(self, desktop: DesktopControl, vision: VisionClient, audit_dir: str,
                 max_steps: int = 15, log_file: Optional[str] = None,
                 cdp_port: int = 9222, verify_attempts: int = 5,
                 verify_seconds: float = 20.0, max_slippage_pct: Optional[float] = 1.0,
                 max_slippage_usd: float = 0.0):
        self.desktop = desktop
        self.vision = vision
        self.audit_dir = audit_dir
        self.max_steps = max(3, int(max_steps))
        self.log_file = log_file
        self.cdp_port = int(cdp_port)
        # verificación de "ya está rebalanceada": N intentos cada X segundos
        # (la red puede tardar en reflejar la nueva posición)
        self.verify_attempts = max(1, int(verify_attempts))
        self.verify_seconds = max(2.0, float(verify_seconds))
        # compuerta anti-slippage: None = sin límite (no recomendado)
        self.max_slippage_pct = None if max_slippage_pct is None else float(max_slippage_pct)
        self.max_slippage_usd = max(0.0, float(max_slippage_usd))
        self._im = _im_binary()
        if not self._im:
            log.debug("ImageMagick no disponible: sin rejilla ni detección de cambios")

    # -- auditoría ----------------------------------------------------------

    def _save_shot(self, png: bytes, attempt: str, step: int) -> Optional[str]:
        try:
            os.makedirs(self.audit_dir, exist_ok=True)
            path = os.path.join(self.audit_dir, f"{attempt}-step{step:02d}.png")
            with open(path, "wb") as fh:
                fh.write(png)
            return path
        except OSError as err:
            log.warning("No se pudo guardar la captura de auditoría: %s", err)
            return None

    def _log_step(self, text: str) -> None:
        log.info("%s", text)
        if self.log_file:
            try:
                with open(self.log_file, "a", encoding="utf-8") as fh:
                    fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {text}\n")
            except OSError:
                pass

    # -- visión auxiliar -----------------------------------------------------

    def _verify_visible(self, png: bytes, description: str) -> Optional[Tuple[int, int, str]]:
        """Segunda llamada estricta: ¿se ve el elemento descrito en la captura?

        Devuelve (x, y, etiqueta) si es visible, o None. No se fía de la primera
        decisión del modelo: es la compuerta anti-alucinación.
        """
        prompt = (
            "VERIFICACIÓN ESTRICTA. ¿En esta captura de pantalla se ve VISIBLEMENTE lo siguiente?\n"
            f"{description}\n\n"
            "Si NO está visible o estás seguro al 100% de su presencia, responde visible=false. "
            "No inventes: mirar mal cuenta como fallo tuyo. "
            'Responde SOLO JSON: {"visible": true|false, "x": <centro del elemento>, '
            '"y": <ídem>, "label": "<texto o icono exacto que ves>"}'
        )
        decision = self.vision.analyze(png, prompt)
        if not decision.get("visible"):
            return None
        x, y = _as_coord(decision.get("x")), _as_coord(decision.get("y"))
        if x is None or y is None:
            return None
        return x, y, str(decision.get("label", ""))

    def _element_description(self, phase: str, pair: str) -> Optional[str]:
        if phase == "rebalance_button":
            return (f"el botón de rebalanceo: un pequeño icono de BALANZA dentro del grupo de "
                    f"iconos de acción al borde derecho de la fila de la posición {pair} en la "
                    f'tabla de vfat.io (equivale al aria-label "Rebalance {pair}")')
        if phase == "confirm_vfat":
            return ("un botón \"Confirm\"/\"Confirmar\" dentro de un modal o panel de rebalanceo "
                    "ABIERTO sobre la página de vfat.io (ventana superpuesta con el detalle del "
                    "rebalanceo y el slippage); la página de fondo NO cuenta")
        if phase == "confirm_wallet":
            return ("el botón \"Confirm\"/\"Confirmar\" dentro del POPUP flotante de la wallet "
                    "Zerion del navegador (mini-ventana superpuesta, normalmente cerca de la "
                    "esquina superior derecha del navegador); la página de fondo NO cuenta")
        return None

    # -- flujo ---------------------------------------------------------------

    def run(self, pair: str, chain_name: str, position_key: str = "",
            value_usd: float = 0.0) -> RebalanceResult:
        """Pipeline híbrido: CDP determinista primero; visión solo si no hay CDP.

        Si el pipeline CDP ya ha pulsado algo, NO se pasa al bucle de visión
        (evitaría dobles rebalanceos): se aborta con el motivo y auditoría.
        """
        attempt = time.strftime("%Y%m%d-%H%M%S")
        steps: List[FlowStep] = []
        result = RebalanceResult(success=False, reason="", steps=steps,
                                 pair=pair, position_key=position_key)
        self._log_step(f"[{attempt}] Iniciando rebalanceo de {pair}" +
                       (f" ({chain_name})" if chain_name else ""))

        if ensure_cdp_helium(self.cdp_port):
            cdp = CdpClient(port=self.cdp_port)
            try:
                ok, reason, clicked = self._rebalance_via_cdp(cdp, pair, attempt, steps, value_usd)
                if ok:
                    result.success = True
                    result.reason = reason
                    return result
                result.reason = reason + (" (se pulsó algo; no se reintenta automáticamente "
                                          "para evitar dobles rebalanceos)" if clicked else "")
                return result
            except Exception as err:
                log.exception("Pipeline CDP falló")
                result.reason = f"pipeline CDP falló: {err}"
                return result

        self._log_step(f"[{attempt}] Sin CDP disponible; intentando bucle de visión…")
        return self._run_vision_loop(pair, chain_name, position_key, value_usd, attempt)

    # -- pipeline determinista por CDP ---------------------------------------

    def _slippage_gate_reason(self, dialog_text: str, value_usd: float) -> Optional[str]:
        """Motivo FATAL si el slippage del diálogo no se puede leer o excede los
        límites configurados; None si se puede confirmar con seguridad.
        Se evalúa SIEMPRE antes del click de confirm en vfat."""
        if self.max_slippage_pct is None and self.max_slippage_usd <= 0:
            return None
        slippage_pct = _parse_slippage(dialog_text)
        if slippage_pct is None:
            if self.max_slippage_pct is not None:
                return (f"FATAL: no se pudo leer el slippage del diálogo "
                        f"(límite configurado {self.max_slippage_pct}%): no se confirma "
                        "a ciegas. Revisa las capturas de auditoría.")
            return None
        if self.max_slippage_pct is not None and slippage_pct > self.max_slippage_pct:
            return (f"FATAL: slippage del diálogo {slippage_pct}% supera el límite "
                    f"REBALANCE_MAX_SLIPPAGE_PCT={self.max_slippage_pct}%;")
        if self.max_slippage_usd > 0 and value_usd > 0:
            estimado_usd = slippage_pct / 100.0 * value_usd
            if estimado_usd > self.max_slippage_usd:
                return (f"FATAL: slippage estimado ≈${estimado_usd:.2f} "
                        f"({slippage_pct}% de ${value_usd:,.2f}) supera "
                        f"REBALANCE_MAX_SLIPPAGE_USD={self.max_slippage_usd};")
        return None

    def _rebalance_via_cdp(self, cdp: "CdpClient", pair: str, attempt: str,
                           steps: List[FlowStep], value_usd: float = 0.0) -> Tuple[bool, str, bool]:
        """Wrapper: garantiza el REFRESCO FINAL de la página en cualquier salida
        (éxito, FATAL de slippage, fallo o excepción) para que el siguiente
        intento empiece siempre de cero: sin modales abiertos ni estado stale."""
        try:
            return self._rebalance_via_cdp_inner(cdp, pair, attempt, steps, value_usd)
        finally:
            try:
                targets = cdp.targets()
                t = next((t for t in targets
                          if t.get("type") == "page" and "vfat.io" in (t.get("url") or "")), None)
                if t:
                    cdp.attach(t["webSocketDebuggerUrl"])
                    cdp.call("Page.reload", {})
                    self._log_step(f"[{attempt}] página recargada al final (limpieza: modales "
                                   "cerrados, el siguiente intento empieza de 0)")
                    time.sleep(5.0)
            except Exception as err:
                log.debug("reload final falló: %s", err)

    def _rebalance_via_cdp_inner(self, cdp: "CdpClient", pair: str, attempt: str,
                                 steps: List[FlowStep],
                                 value_usd: float = 0.0) -> Tuple[bool, str, bool]:
        """Devuelve (éxito, motivo, se_ha_pulsado_algo).

        Pasos: pestaña vfat → botón "Rebalance <par>" (por aria-label) → dialogo
        con slippage (se lee y audita) → Confirm de vfat → popup de Zerion →
        Confirm → verificar que el botón de rebalanceo desapareció.
        """

        def record(action: str, x, y, phase: str, note: str, text: str = "",
                   verified: bool = True) -> None:
            step = FlowStep(len(steps) + 1, action, x, y, phase, note, text)
            step.verified = verified
            steps.append(step)
            self._log_step(f"[{attempt}] {step.describe()}")

        def audit(tag: str) -> None:
            try:
                png, _ = self.desktop.screenshot()
                os.makedirs(self.audit_dir, exist_ok=True)
                with open(os.path.join(self.audit_dir, f"{attempt}-{tag}.png"), "wb") as fh:
                    fh.write(png)
            except Exception as err:
                log.debug("Captura %s falló: %s", tag, err)

        clicked = False

        # 1) pestaña de vfat
        target = next((t for t in cdp.targets()
                       if t.get("type") == "page" and "vfat.io" in (t.get("url") or "")), None)
        if target is None:
            cdp.open_target("https://vfat.io/positions")
            time.sleep(8.0)
            target = next((t for t in cdp.targets()
                           if t.get("type") == "page" and "vfat.io" in (t.get("url") or "")), None)
            if target is None:
                return False, "no hay pestaña de vfat.io en el navegador", clicked
        cdp.attach(target["webSocketDebuggerUrl"])
        record("wait", None, None, "focus", f"adjunta a la pestaña: {target.get('title', '')[:60]}")

        # REFRESCO INICIAL: cada intento empieza de cero (limpia modales/stale de
        # intentos anteriores interrumpidos)
        try:
            cdp.call("Page.reload", {})
            self._log_step(f"[{attempt}] página recargada al inicio del intento")
            time.sleep(8.0)
        except Exception as err:
            log.debug("reload inicial falló: %s", err)

        # 2) botón de rebalanceo por aria-label
        selector = json.dumps(f'[aria-label^="Rebalance"][aria-label*="{pair}"]')
        btn = None
        for intento in range(4):
            try:
                btn = cdp.evaluate(_JS_RECT.format(sel=selector))
            except CdpError as err:
                log.debug("evaluate del botón falló: %s", err)
            if btn and btn.get("found"):
                break
            self._log_step(f"[{attempt}] Botón 'Rebalance {pair}' no está en el DOM "
                           f"(intento {intento + 1}/4)…")
            time.sleep(6.0)
            targets = cdp.targets()
            target = next((t for t in targets
                           if t.get("type") == "page" and "vfat.io" in (t.get("url") or "")), None)
            if target:
                cdp.attach(target["webSocketDebuggerUrl"])
        if not (btn and btn.get("found")):
            audit("no-button")
            return False, ("no hay botón de rebalanceo para ese par en el DOM "
                           "(¿posición en rango, otra wallet o página sin cargar?)"), clicked
        # ¿el diálogo ya está abierto con este par? (p. ej. reintento manual)
        pre = None
        try:
            pre = cdp.evaluate(_JS_CONFIRM_IN_DIALOG)
        except CdpError:
            pre = None
        if pre and pre.get("dialog") and pair.lower() in (pre.get("dialogText") or "").lower():
            record("wait", None, None, "rebalance_button",
                   "el diálogo ya estaba abierto con este par; no se vuelve a pulsar el botón",
                   text=str(pre.get("dialogText", ""))[:300])
        else:
            x, y = int(btn["x"]), int(btn["y"])
            record("click", x, y, "rebalance_button", f"DOM: {btn.get('label', '')[:70]!r}")
            _cdp_click(cdp, x, y)
            clicked = True

        # 3) dialogo de vfat (slippage + acción)
        decision = None
        deadline = time.time() + 30.0
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                decision = cdp.evaluate(_JS_CONFIRM_IN_DIALOG)
            except CdpError:
                decision = None
                continue
            if decision and decision.get("found"):
                break
        if not (decision and decision.get("found")):
            audit("no-dialog")
            modal_state = (decision or {}).get("dialogText", "")
            return False, ("el dialogo de rebalanceo no apareció o no tiene botón de acción "
                           + (f"; contenido visto: {modal_state[:200]!r}" if modal_state else "")), clicked
        # COMPUETA ANTI-SLIPPAGE: comprobar ANTES de pulsar el Confirm (en este
        # punto solo se ha abierto el diálogo; abortar no deja efectos).
        dialog_text = str(decision.get("dialogText", ""))
        fatal = self._slippage_gate_reason(dialog_text, value_usd)
        if fatal:
            audit("slippage-excedido")
            record("fail", None, None, "confirm_vfat", "compuerta anti-slippage",
                   text=fatal)
            return False, fatal + " NO se confirma la operación.", clicked
        slippage_pct = _parse_slippage(dialog_text)
        record("read", None, None, "confirm_vfat", "dialogo leído por DOM",
               text=(f"slippage={slippage_pct}% (límite {self.max_slippage_pct}%) · "
                     f"{dialog_text[:400]}"))
        dx, dy = int(decision["x"]), int(decision["y"])
        record("click", dx, dy, "confirm_vfat", f"DOM: {decision.get('text', '')!r}")
        _cdp_click(cdp, dx, dy)

        # 4) popup de Zerion: un target chrome-extension NUEVO tras el click
        known = {t.get("id") for t in cdp.targets()}
        popup = None
        deadline = time.time() + 60.0
        while time.time() < deadline:
            time.sleep(2.0)
            for t in cdp.targets():
                if (t.get("type") == "page"
                        and (t.get("url") or "").startswith("chrome-extension://")
                        and t.get("id") not in known):
                    popup = t
                    break
            if popup:
                break
        if popup is None:
            audit("no-wallet-popup")
            return False, ("no apareció el popup de la wallet tras confirmar en vfat "
                           "(¿wallet bloqueada? ¿requiere login?)"), clicked
        popup_cdp = CdpClient(port=self.cdp_port)
        popup_cdp.attach(popup["webSocketDebuggerUrl"])
        record("wait", None, None, "confirm_wallet", f"popup de wallet: {popup.get('title', '')[:50]}")

        # desbloqueo de wallet: si pide contraseña, abortar con aviso claro
        state = popup_cdp.evaluate(_JS_WALLET_STATE)
        if state and state.get("locked"):
            audit("wallet-locked")
            return False, "FATAL: la wallet está bloqueada (pide contraseña): ábrela y "                           "desbloquéala antes de dejar el demonio rebalancear", clicked
        wbtn = None
        deadline = time.time() + 30.0
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                state = popup_cdp.evaluate(_JS_WALLET_STATE)
            except CdpError:
                state = None
                continue
            if state and state.get("found"):
                wbtn = state
                break
            if state and state.get("locked"):
                audit("wallet-locked")
                return False, "FATAL: la wallet se bloqueó a mitad del flujo", clicked
        if wbtn is None:
            audit("no-wallet-confirm")
            body = (state or {}).get("text", "")
            return False, ("no se encontró el botón Confirm en el popup de la wallet "
                           + (f"; texto visto: {body[:200]!r}" if body else "")), clicked
        record("click", int(wbtn["x"]), int(wbtn["y"]), "confirm_wallet",
               f"DOM: {wbtn.get('text', '')!r}")
        _cdp_click(popup_cdp, int(wbtn["x"]), int(wbtn["y"]))

        # 5) esperar cierre del popup y verificar que el botón desapareció
        deadline = time.time() + 60.0
        closed = False
        while time.time() < deadline:
            time.sleep(3.0)
            alive = [t for t in cdp.targets() if t.get("id") == popup.get("id")]
            if not alive:
                closed = True
                break
        # verificación final configurable: recargar vfat y comprobar si el botón
        # sigue (la posición re-creada en rango ya no tiene botón de rebalanceo).
        # La red puede tardar en reflejar el cambio: verify_attempts intentos
        # separados verify_seconds segundos.
        gone = False
        last_check = None
        for intento in range(1, self.verify_attempts + 1):
            time.sleep(self.verify_seconds)
            try:
                targets = cdp.targets()
                target = next((t for t in targets
                               if t.get("type") == "page" and "vfat.io" in (t.get("url") or "")), None)
                if target is None:
                    continue
                cdp.attach(target["webSocketDebuggerUrl"])
                cdp.call("Page.reload", {})
                time.sleep(8.0)  # carga de la página tras el reload
                check = cdp.evaluate(_JS_RECT.format(sel=selector))
                last_check = check
                if not (check and check.get("found")):
                    gone = True
                    record("wait", None, None, "verify",
                           f"verificación {intento}/{self.verify_attempts}: botón ya no está "
                           "(posición rebalanceada)")
                    break
                self._log_step(f"[{attempt}] verificación {intento}/{self.verify_attempts}: "
                               "el botón sigue en el DOM (red aún sin reflejar el cambio)…")
            except Exception as err:
                log.debug("verificación %d falló: %s", intento, err)
        audit("final")
        if gone:
            record("done", None, None, "verify", "popup cerrado ✔ · posición rebalanceada")
            return True, "rebalanceo confirmado: la posición ya no está fuera de rango", clicked
        still_visible = bool(last_check and last_check.get("found"))
        record("done", None, None, "verify",
               ("popup cerrado ✔ · el botón SIGUE tras "
                f"{self.verify_attempts} verificaciones cada {int(self.verify_seconds)} s "
                "(tx posiblemente pendiente o fallida)") if still_visible
               else "popup cerrado ✔ · no se pudo verificar en el DOM (pagina/no-boton)")
        if closed and not still_visible:
            return True, ("transacción firmada y popup cerrado; sin confirmación del DOM "
                          f"tras {self.verify_attempts}×{int(self.verify_seconds)}s "
                          "(el próximo ciclo del demonio lo comprobará por MCP)"), clicked
        if closed:
            return True, ("transacción firmada y popup cerrado, pero la posición SIGUE fuera de "
                          f"rango tras {self.verify_attempts}×{int(self.verify_seconds)}s "
                          "(puede ser retraso de red o tx fallida; el próximo ciclo por MCP lo "
                          "confirmará y el cooldown evita rebalancear de nuevo enseguida)"), clicked
        return False, "el popup de la wallet no se cerró tras el Confirm", clicked

    # -- pipeline determinista por AT-SPI ------------------------------------

    def _read_slippage_vision(self, png: bytes) -> Optional[float]:
        """Lee el % de slippage del diálogo por visión (respaldo sin CDP)."""
        try:
            decision = self.vision.analyze(png,
                "Lee el campo 'Slippage' del diálogo/panel visible en la captura. "
                'Responde SOLO JSON: {"slippage_pct": <número o null si no se ve>} '
                "sin inventar: si no lo ves claro, null.", max_tokens=60)
            value = decision.get("slippage_pct")
            return float(value) if value is not None else None
        except Exception:
            return None

    def _read_modal_note(self) -> str:
        """Una captura + visión para registrar qué decía el modal (slippage, importes)."""
        try:
            png, _ = self.desktop.screenshot()
            decision = self.vision.analyze(png,
                "Lee el modal o panel visible sobre la página de vfat.io (si lo hay). "
                'Responde SOLO JSON: {"slippage": "<texto>", "amounts": "<importes que veas>", '
                '"note": "<1 frase>"}', max_tokens=200)
            return " | ".join(str(v) for k, v in decision.items() if v)
        except Exception as err:
            log.debug("Lectura del modal por visión falló: %s", err)
            return "(no disponible)"

    # -- bucle de visión (respaldo) ------------------------------------------

    def _run_vision_loop(self, pair: str, chain_name: str, position_key: str,
                         value_usd: float, attempt: str) -> RebalanceResult:
        steps: List[FlowStep] = []
        result = RebalanceResult(success=False, reason="", steps=steps,
                                 pair=pair, position_key=position_key)

        task = (
            f"Posición objetivo: {pair}" + (f" en {chain_name}" if chain_name else "") +
            " (fuera de rango" + (f", valor ≈ ${value_usd:.2f}" if value_usd else "") + ").\n"
            "Está en la página https://vfat.io/positions del navegador Helium, cuya wallet (Zerion) "
            "ya está conectada. Ejecuta el flujo completo: localizar la fila (traer el navegador al "
            "frente si hace falta), pulsar su botón de rebalanceo (balanza), aceptar el modal de "
            "slippage/confirmación de vfat y confirmar la transacción en el popup de Zerion."
        )
        prev_shot: Optional[bytes] = None
        screen_changed: Optional[bool] = None
        wallet_confirmed = False

        for step_index in range(1, self.max_steps + 1):
            png, origin = self.desktop.screenshot()
            shot_path = self._save_shot(png, attempt, step_index)
            if prev_shot is not None and self._im:
                diff = _pixel_diff_count(self._im, prev_shot, png)
                if diff is not None:
                    screen_changed = diff > self._DIFF_THRESHOLD
            prev_shot = png

            model_png = png
            if self._im:
                gridded = _with_grid(png, self._im)
                if gridded:
                    model_png = gridded

            prompt = SYSTEM_RULES + "\nCONTEXTO DEL TRABAJO:\n" + task
            if steps:
                last = steps[-1]
                effect = ""
                if screen_changed is not None:
                    effect = (" → la pantalla CAMBIÓ" if screen_changed
                              else " → la pantalla NO cambió (fallaste el objetivo o el click no "
                                   "hizo nada: reexamina dónde está realmente el elemento)")
                effect_note = " · verificado: sí" if last.verified else ""
                prompt += "\n\nACCIÓN ANTERIOR: " + last.describe() + effect + effect_note
                if last.rejected:
                    prompt += ("\nTu propuesta anterior fue RECHAZADA por la verificación: el "
                               "elemento que dijiste no está visible en la captura. NO repitas esa "
                               "acción; busca el elemento real o informa con 'fail'.")

            try:
                decision = self.vision.analyze(model_png, prompt)
            except VisionError as err:
                result.reason = f"error del modelo de visión en el paso {step_index}: {err}"
                self._log_step(f"[{attempt}] {result.reason}")
                return result

            action = str(decision.get("action", "")).strip().lower()
            note = str(decision.get("note", "")).strip()
            phase = str(decision.get("phase", "")).strip().lower()
            text = str(decision.get("text", "")).strip()
            evidence = str(decision.get("evidence", "")).strip()
            x, y = _as_coord(decision.get("x")), _as_coord(decision.get("y"))

            step = FlowStep(step_index, action, x, y, phase, note, text, shot_path,
                            evidence=evidence)
            steps.append(step)
            self._log_step(f"[{attempt}] {step.describe()}" +
                           (f" · evidencia={evidence!r}" if evidence else ""))

            if action == "done":
                if wallet_confirmed:
                    result.success = True
                    result.reason = note or "flujo completado por la visión"
                else:
                    result.reason = ("la visión declaró 'done' sin haber verificado el Confirm "
                                     "de la wallet (posible alucinación); revisa las capturas")
                return result
            if action == "fail":
                result.reason = note or "la visión reportó un bloqueo"
                return result

            if action == "click":
                if x is None or y is None:
                    result.reason = "la visión pidió click sin coordenadas"
                    return result
                if phase == "confirm_vfat" and self.max_slippage_pct is not None:
                    leido = self._read_slippage_vision(model_png)
                    if leido is None:
                        step.rejected = True
                        self._log_step(f"[{attempt}] ✋ Confirm RECHAZADO: no se pudo leer el "
                                       "slippage en la captura (compuerta anti-slippage)")
                        time.sleep(3.0)
                        continue
                    if leido > self.max_slippage_pct:
                        result.reason = (f"FATAL: slippage leído por visión {leido}% supera el "
                                         f"límite {self.max_slippage_pct}%")
                        self._log_step(f"[{attempt}] {result.reason}")
                        return result
                if phase in self.CRITICAL_PHASES and self._im:
                    desc = self._element_description(phase, pair)
                    if desc:
                        verified = self._verify_visible(model_png, desc)
                        if verified is None:
                            step.rejected = True
                            self._log_step(f"[{attempt}] ✋ click RECHAZADO en fase {phase}: "
                                           "la verificación no vio el elemento")
                            time.sleep(3.0)
                            continue
                        x, y = verified[0], verified[1]
                        step.verified = True
                        step.x, step.y = x, y
                        self._log_step(f"[{attempt}] ✔ verificado en ({x},{y}): {verified[2]!r}")
                self.desktop.click(x, y)
                if phase == "confirm_wallet":
                    wallet_confirmed = True
            elif action == "scroll":
                if x is None or y is None:
                    x, y = 800, 540
                self.desktop.scroll(x, y, direction="down", ticks=3)
            elif action == "wait":
                time.sleep(6.0)
            else:
                result.reason = f"acción no reconocida del modelo: {action!r}"
                return result

        result.reason = f"límite de {self.max_steps} pasos alcanzado sin confirmar el rebalanceo"
        return result

def _as_coord(value: Any) -> Optional[int]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0 or number > 20000:
        return None
    return int(number)
