# vfat-position-watchdog

Demonio de terminal (Linux, Python 3.8+, **solo librería estándar**) que vigila
indefinidamente las **posiciones LP abiertas de una wallet** mediante el MCP
público de [vfat](https://vfat.io/mcp#tools) y envía un aviso por **Telegram**
en cada ejecución en la que alguna posición de liquidez concentrada esté
**fuera de rango**.

```
┌────────────┐   cada CHECK_INTERVAL_SECONDS    ┌──────────────┐
│ vfat_watchdog.py ─────────────────────────────▶ │ MCP vfat.io  │
│ (demonio)  │   tools/call:                     │  (HTTP)      │
│            │   get_wallet_portfolio             └──────────────┘
│            │        │  tickLow/tickUp vs tick actual del pool
│            │        ▼
│            │   ¿alguna posición fuera de rango? ──▶ 🚨 Telegram
│            │        │
│            │        └─ REBALANCE_ENABLED=true ──▶ 🤖 rebalancea solo por
│            │              escritorio (vfat_rebalance.py) guiado por visión,
│            │              y confirma la tx en la wallet Zerion
└────────────┘
```

## Cómo decide si una posición está fuera de rango

El tool `get_wallet_portfolio` del MCP devuelve, para cada posición NFT de
liquidez concentrada (Uniswap V3, Aerodrome Slipstream, etc.), el rango de la
posición (`nft.tickLow` / `nft.tickUp`) y el tick actual del pool (`tick`). La
posición está **en rango** si:

```
tickLow ≤ tick ≤ tickUp
```

Las posiciones sin rango (pares clásicos sin liquidez concentrada) se
registran en el log como *no vigilables* pero no generan avisos. El precio
humano se recalcula como `1.0001^tick · 10^(dec0−dec1)` para mostrar el
porcentaje de distancia al límite del rango.

## Instalación

```bash
# 1) Python 3.8+ (no hay dependencias externas)
python3 --version

# 2) Configuración
cp .env.example .env
nano .env          # wallet, bot de Telegram, etc.

# 3) Dar permisos de ejecución
chmod +x vfat_watchdog.py
```

### Crear el bot de Telegram

1. Habla con [@BotFather](https://t.me/BotFather) → `/newbot` → copia el token.
2. Escribe un mensaje a tu bot (o al canal/grupo donde lo añadas).
3. Obtén el `chat_id` abriendo `https://api.telegram.org/bot<TOKEN>/getUpdates`
   y copiando `result[].message.chat.id`.

## Uso

```bash
./vfat_watchdog.py                    # demonio: bucle infinito cada 3 min
./vfat_watchdog.py --env /ruta/.env   # fichero de configuración alternativo
./vfat_watchdog.py --interval 60      # pisa CHECK_INTERVAL_SECONDS
./vfat_watchdog.py --once             # una comprobación y sale (ideal para cron)
./vfat_watchdog.py --once --dry-run   # igual pero sin enviar Telegram (pruebas)
./vfat_watchdog.py --verbose          # logs de depuración
./vfat_watchdog.py --rebalance-once   # rebalancea ya la primera posición fuera de rango
```

## Auto-rebalanceo por escritorio (opcional)

Con `REBALANCE_ENABLED=true` y un modelo de visión (p. ej. Ollama con un modelo
multimodal como `gemma4`), el demonio ya no se queda en avisar: al detectar una
posición fuera de rango **toma el control del escritorio y la rebalancea solo**.

Requisitos de la sesión (una vez, antes de dejar el demonio corriendo):

1. Escritorio GNOME Wayland con sesión activa (probado en CachyOS; el número de
   monitores da igual: la captura es de toda la pantalla).
2. Helium Browser abierto en `https://vfat.io/positions`, con la wallet Zerion
   ya conectada (la sesión/cache del navegador la mantiene él). Puede estar en
   cualquier monitor o en segundo plano; el flujo lo trae al frente si hace falta.
3. `python-dbus` y `at-spi2-core` (ya vienen con GNOME).
4. **Helium abierto por ti con CDP**: el demonio SE ADJUNTA a la instancia que
   dejaste abierta; **nunca la reinicia** (la wallet Zerion no conserva su
   sesión al reabrir el proceso). El fichero `helium.desktop` de este repo
   incluye `--remote-debugging-port=9222`: cópialo a
   `~/.local/share/applications/` para que cualquier Helium que abras ya
   traiga CDP. Si está corriendo sin CDP, el demonio avisa y no toca nada.

El flujo es **híbrido CDP + visión**: se adjunta por DevTools Protocol al
Helium abierto (puerto `CDP_PORT`, por defecto 9222) y localiza el botón
`Rebalance <par>` por su aria-label en el DOM, lee el dialogo de slippage y
confirma con clicks de confianza que no mueven tu ratón; el popup de Zerion
aparece como target aparte y se confirma igual. La visión (portal XDG + modelo)
queda para auditar capturas y como respaldo si no hay CDP. Cada fase queda
auditada en `REBALANCE_SCREENSHOT_DIR` (capturas + `flow.log`) y el resultado
se notifica por Telegram. Restricciones de seguridad: solo se pulsan elementos
del flujo de rebalanceo (jamás Withdraw/Swap/ajustes), se rebalancea **una
posición por ciclo** y cada posición tiene un cooldown
(`REBALANCE_COOLDOWN_MINUTES`) para no entrar en bucle. En `--dry-run` el
rebalanceo nunca toca el navegador ni el escritorio. Si el flujo ya pulsó algo
y falla a mitad, NO reintenta solo (evita dobles rebalanceos).

> ⚠️ El confirm final de Zerion firma una transacción real. El demonio está
> pensado para posiciones pequeñas o para quien asume el riesgo del rebalanceo
> automático; usa `REBALANCE_MAX_VALUE_USD` para poner un techo.

Parar el demonio: `Ctrl+C` o `SIGTERM` (termina limpiamente tras el ciclo en
curso). En segundo plano: `nohup ./vfat_watchdog.py >/dev/null 2>&1 &`.

### Primeras pruebas recomendadas

```bash
./vfat_watchdog.py --once --dry-run   # ¿lee bien las posiciones?
./vfat_watchdog.py --once             # ¿llega el mensaje de arranque a Telegram?
```

## Configuración (`.env`)

| Variable | Por defecto | Descripción |
|---|---|---|
| `WALLET_ADDRESS` | — | **Obligatoria.** Wallet EVM a vigilar (admite lista separada por comas, máx. 5). |
| `TELEGRAM_BOT_TOKEN` | — | Obligatorio salvo `--dry-run`. Token de @BotFather. |
| `TELEGRAM_CHAT_ID` | — | Obligatorio salvo `--dry-run`. Chat/canal destino. |
| `CHECK_INTERVAL_SECONDS` | `180` | Segundos entre comprobaciones (3 min). |
| `CHAIN_IDS` | *(todas)* | Filtro opcional de chains, p. ej. `8453,42161`. |
| `ALERT_ONLY_CHANGES` | `false` | `true` = avisa solo al *cambiar* a fuera de rango en vez de en cada ejecución. |
| `ALERT_ON_RECOVERY` | `true` | Avisa también cuando la posición vuelve a entrar en rango. |
| `NOTIFY_ON_START` | `true` | Mensaje de bienvenida al arrancar. |
| `NOTIFY_ON_ERROR` | `true` | Avisa si una comprobación falla y cuando se recupera. |
| `HEARTBEAT_HOURS` | `0` | Resumen periódico "todo en orden" (0 = desactivado). |
| `LOG_FILE` | *(stdout)* | Fichero adicional de log. |
| `MCP_URL` | `https://mcp.vfat.io/mcp` | Endpoint del MCP (no requiere API key). |
| `REBALANCE_ENABLED` | `false` | Auto-rebalanceo por escritorio (ver sección anterior). |
| `VISION_API_URL` | — | Endpoint del modelo de visión, compatible con OpenAI (Ollama: `http://host:8080/v1`). |
| `VISION_API_KEY` | — | API key si el endpoint la pide (Ollama normalmente no). |
| `VISION_MODEL` | `gemma4` | Modelo con visión. |
| `REBALANCE_COOLDOWN_MINUTES` | `30` | Minutos de espera por posición tras un intento de rebalanceo. |
| `REBALANCE_MAX_VALUE_USD` | *(sin límite)* | Omite posiciones por encima de este valor. |
| `REBALANCE_MAX_STEPS` | `15` | Máximo de pasos del flujo de visión por intento. |
| `REBALANCE_VERIFY_ATTEMPTS` | `5` | Intentos para verificar que la posición quedó rebalanceada tras la tx (la red tarda en reflejarla). |
| `REBALANCE_VERIFY_SECONDS` | `20` | Segundos entre intentos de verificación. |
| `REBALANCE_MAX_SLIPPAGE_PCT` | `1.0` | **Compuerta anti-slippage**: aborta sin firmar si el slippage del diálogo supera este % o si no se puede leer. Vacío/0 = sin límite (NO recomendado). |
| `REBALANCE_MAX_SLIPPAGE_USD` | *(sin límite)* | Aborta si el slippage estimado en $ (pct × valor de la posición vía MCP) supera este importe. |
| `REBALANCE_SCREENSHOT_DIR` | `./rebalance-screens` | Directorio de auditoría (capturas + `flow.log`). |
| `CDP_PORT` | `9222` | Puerto DevTools de Helium para el flujo determinista. |

## Ejecutar como servicio (systemd)

```bash
sudo cp vfat-watchdog.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vfat-watchdog
journalctl -u vfat-watchdog -f          # ver logs
```

## Ejecutar con cron (alternativa a systemd)

```cron
*/3 * * * * cd /home/ubuntu/CryptoRobotFlash && ./vfat_watchdog.py --once >> watchdog.cron.log 2>&1
```

## Pruebas

`tests/test_watchdog.py` verifica con datos sintéticos el cálculo de rango, el
precio humano (`1.0001^tick · 10^(dec0−dec1)`), el filtrado por wallet/chain,
los avisos de salida y de retorno a rango, y el modo `ALERT_ONLY_CHANGES`:

```bash
python3 tests/test_watchdog.py
```

`tests/test_rebalance.py` cubre el parser de respuestas del modelo de visión,
la selección de candidatas (cooldown/límite de valor) y la configuración del
rebalanceo:

```bash
python3 tests/test_rebalance.py
```

## Notas

- **Rate limit**: el MCP de vfat limita las peticiones; el demonio hace 1
  llamada cada 3 minutos (hasta 5 wallets por llamada), muy por debajo del
  límite. Ante errores HTTP 429/5xx reintenta con backoff.
- **Errores transitorios**: si una comprobación falla (red, MCP caído) el
  demonio no muere: lo registra, avisa por Telegram y reintenta en el siguiente
  ciclo. Con `--once` el proceso termina con código 1 para que cron lo detecte.
- **Sin claves privadas** (salvo auto-rebalanceo activo): en modo solo
  vigilancia el demonio nunca firma ni envía transacciones. El auto-rebalanceo
  sí confirma en la wallet, pero apoyándose en la sesión del navegador que tú
  dejaste abierta; el demonio nunca toca claves.
- El estado "en rango / fuera de rango" entre reinicios se mantiene en memoria;
  con `ALERT_ONLY_CHANGES=true`, tras reiniciar el demonio se avisa otra vez de
  las posiciones que sigan fuera de rango.
