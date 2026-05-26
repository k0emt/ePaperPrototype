#!/usr/bin/env python3
"""
ft818_poller.py — Poll Yaesu FT-818 status via hamlib.

Usage:
    python3 ft818_poller.py                    # continuous polling with ft818_config.json
    python3 ft818_poller.py -c my_config.json  # custom config file
    python3 ft818_poller.py --once             # single poll then exit
    python3 ft818_poller.py --json             # output each poll as JSON

Requirements:
    sudo apt install python3-hamlib  (Debian/Raspberry Pi OS)
    or: pip install hamlib  (may vary by platform)
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import Hamlib
except ImportError:
    print(
        "ERROR: Hamlib Python bindings not found.\n"
        "  Debian/Raspbian: sudo apt install python3-hamlib\n"
        "  Other:           pip install hamlib"
    )
    sys.exit(1)

DEFAULT_CONFIG = "ft818_config.json"

# ---------------------------------------------------------------------------
# Band lookup
# ---------------------------------------------------------------------------

BAND_EDGES = [
    (1_800_000,  2_000_000,  "160m"),
    (3_500_000,  4_000_000,  "80m"),
    (5_000_000,  5_500_000,  "60m"),
    (7_000_000,  7_300_000,  "40m"),
    (10_100_000, 10_150_000, "30m"),
    (14_000_000, 14_350_000, "20m"),
    (18_068_000, 18_168_000, "17m"),
    (21_000_000, 21_450_000, "15m"),
    (24_890_000, 24_990_000, "12m"),
    (28_000_000, 29_700_000, "10m"),
    (50_000_000, 54_000_000,  "6m"),
    (144_000_000, 148_000_000, "2m"),
    (430_000_000, 450_000_000, "70cm"),
]


def freq_to_band(freq_hz: float) -> str:
    for low, high, name in BAND_EDGES:
        if low <= freq_hz <= high:
            return name
    return "---"


# ---------------------------------------------------------------------------
# Filter width label
# ---------------------------------------------------------------------------

def filter_label(rig, mode: int, passband: int, filter_widths: dict) -> str:
    """Return a human-readable filter description for the given mode/passband."""
    mode_str = Hamlib.rig_strrmode(mode)

    # Use user-configured widths if available for this mode
    if mode_str in filter_widths:
        cfg = filter_widths[mode_str]
        wide_hz   = cfg.get("wide")
        narrow_hz = cfg.get("narrow")
        # Pick whichever configured width is closer; do not assume ordering.
        if wide_hz and narrow_hz:
            if abs(passband - narrow_hz) <= abs(passband - wide_hz):
                return f"NARROW ({narrow_hz} Hz)"
            return f"WIDE ({wide_hz} Hz)"

    # Fall back to hamlib's passband_normal / passband_narrow thresholds
    try:
        normal = rig.passband_normal(mode)
        narrow = rig.passband_narrow(mode)
        if narrow and passband <= narrow:
            label = "NARROW"
        elif normal and passband >= normal:
            label = "WIDE"
        else:
            label = "NORMAL"
        return f"{label} ({passband} Hz)"
    except Exception:
        return f"{passband} Hz"


# ---------------------------------------------------------------------------
# S-meter conversion
# ---------------------------------------------------------------------------

def smeter_label(db_over_s9: int) -> str:
    """Convert hamlib STRENGTH (dB relative to S9) to S-unit string."""
    if db_over_s9 > 0:
        return f"S9+{db_over_s9}dB"
    s_unit = 9 + (db_over_s9 // 6)
    s_unit = max(1, min(9, s_unit))
    return f"S{s_unit}"


def resolve_func_token(name: str):
    """Resolve a Hamlib function token across bindings/versions."""
    const_name = f"RIG_FUNC_{name}"
    token = getattr(Hamlib, const_name, None)
    if token is not None:
        return token

    # Older Python bindings may expose parser helpers instead of constants.
    parse_func = getattr(Hamlib, "rig_parse_func", None)
    if callable(parse_func):
        try:
            token = parse_func(name)
            if isinstance(token, int) and token >= 0:
                return token
        except Exception:
            pass

    return None


def resolve_level_token(name: str):
    """Resolve a Hamlib level token across bindings/versions."""
    const_name = f"RIG_LEVEL_{name}"
    token = getattr(Hamlib, const_name, None)
    if token is not None:
        return token

    parse_level = getattr(Hamlib, "rig_parse_level", None)
    if callable(parse_level):
        try:
            token = parse_level(name)
            if isinstance(token, int) and token >= 0:
                return token
        except Exception:
            pass

    return None


def func_read_supported(rig, token) -> bool:
    """Return True when the backend reports readable support for a function token."""
    if token is None:
        return False

    has_get_func = getattr(rig, "has_get_func", None)
    if callable(has_get_func):
        try:
            return bool(has_get_func(token))
        except Exception:
            pass

    # If the binding lacks capability probes, we can only attempt reads.
    return True


def read_func_state(rig, token):
    """Best-effort function-state read across Hamlib Python binding variants.

    Returns: (supported: bool, value: bool)
    """
    if token is None:
        return False, False

    supported = False
    value = False

    # Some builds use get_func(token), others require VFO argument first.
    try:
        val = rig.get_func(token)
        supported = True
        value = value or bool(val)
    except Exception:
        pass

    try:
        val = rig.get_func(Hamlib.RIG_VFO_CURR, token)
        supported = True
        value = value or bool(val)
    except Exception:
        pass

    return supported, value


def read_rit_hz(rig):
    """Best-effort RIT offset read across Hamlib binding/backend variants."""
    candidates = []

    get_rit = getattr(rig, "get_rit", None)
    if callable(get_rit):
        candidates.append(lambda: get_rit())
        candidates.append(lambda: get_rit(Hamlib.RIG_VFO_CURR))

    rit_level = resolve_level_token("RIT")
    if rit_level is not None:
        candidates.append(lambda: rig.get_level_i(rit_level))

    for reader in candidates:
        try:
            rit_hz = reader()
            # FT-818 RIT range is ±9.99 kHz.
            if isinstance(rit_hz, (int, float)) and abs(rit_hz) <= 10_000:
                return True, int(rit_hz)
        except Exception:
            pass

    return False, 0


def read_level_i_value(rig, level_token):
    """Best-effort integer level read across Hamlib binding variants.

    Returns: (supported: bool, value: int)
    """
    if level_token is None:
        return False, 0

    readers = [
        lambda: rig.get_level_i(level_token),
        lambda: rig.get_level_i(Hamlib.RIG_VFO_CURR, level_token),
        lambda: int(round(rig.get_level_f(level_token))),
        lambda: int(round(rig.get_level_f(Hamlib.RIG_VFO_CURR, level_token))),
    ]

    for reader in readers:
        try:
            value = reader()
            if isinstance(value, (int, float)):
                return True, int(value)
        except Exception:
            pass

    return False, 0


def level_read_supported(rig, token) -> bool:
    """Return True when the backend reports readable support for a level token."""
    if token is None:
        return False

    has_get_level = getattr(rig, "has_get_level", None)
    if callable(has_get_level):
        try:
            return bool(has_get_level(token))
        except Exception:
            pass

    return True


def decode_antenna(result) -> str:
    """Decode return payload from rig.get_ant across Hamlib versions."""
    ant_value = result
    if isinstance(result, (tuple, list)) and result:
        ant_value = result[0]

    if isinstance(ant_value, int):
        strant = getattr(Hamlib, "rig_strant", None)
        if callable(strant):
            try:
                return strant(ant_value)
            except Exception:
                pass
        return str(ant_value)

    return str(ant_value)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def load_config(config_path: str) -> dict:
    path = Path(config_path)
    if not path.exists():
        print(f"ERROR: Config file not found: {config_path}")
        sys.exit(1)
    with path.open() as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Radio polling
# ---------------------------------------------------------------------------

def poll_radio(rig: "Hamlib.Rig", enabled_fields: list, filter_widths: dict = None) -> dict:
    """Query all enabled fields from the rig; return a dict of results."""
    all_fields = not enabled_fields  # empty list → poll everything

    def want(field: str) -> bool:
        return all_fields or field in enabled_fields

    data: dict = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    # --- VFO ------------------------------------------------------------------
    if want("vfo"):
        try:
            vfo = rig.get_vfo()
            data["vfo"] = Hamlib.rig_strvfo(vfo)
        except Exception as exc:
            data["vfo"] = f"ERR: {exc}"

    # --- Frequency ------------------------------------------------------------
    if want("frequency"):
        try:
            freq = rig.get_freq()
            data["frequency_hz"] = int(freq)
            data["frequency_mhz"] = round(freq / 1_000_000, 6)
            data["band"] = freq_to_band(freq)
        except Exception as exc:
            data["frequency_hz"] = f"ERR: {exc}"

    # --- Band -----------------------------------------------------------------
    if want("band") and "band" not in data:
        try:
            freq = rig.get_freq()
            data["band"] = freq_to_band(freq)
        except Exception:
            data["band"] = "N/A"

    # --- Mode & filter --------------------------------------------------------
    if want("mode") or want("filter"):
        try:
            mode, passband = rig.get_mode()
            data["mode"] = Hamlib.rig_strrmode(mode)
            if want("filter"):
                data["filter_hz"] = passband
                data["filter"] = filter_label(rig, mode, passband, filter_widths or {})
        except Exception as exc:
            data["mode"] = f"ERR: {exc}"

    # --- S-meter (signal strength) --------------------------------------------
    if want("smeter"):
        try:
            strength = rig.get_level_i(Hamlib.RIG_LEVEL_STRENGTH)
            data["smeter_db"] = strength
            data["smeter"] = smeter_label(strength)
        except Exception as exc:
            data["smeter"] = f"ERR: {exc}"

    # --- PTT state ------------------------------------------------------------
    if want("ptt"):
        try:
            ptt = rig.get_ptt()
            data["ptt"] = "TX" if ptt else "RX"
        except Exception as exc:
            data["ptt"] = f"ERR: {exc}"

    # --- Split operation ------------------------------------------------------
    if want("split"):
        try:
            # Call signature varies by hamlib version; try both forms
            try:
                result = rig.get_split_vfo(Hamlib.RIG_VFO_CURR, Hamlib.RIG_VFO_CURR)
            except TypeError:
                result = rig.get_split_vfo(Hamlib.RIG_VFO_CURR)
            split, tx_vfo = result
            data["split"] = "ON" if split else "OFF"
            if split:
                data["split_tx_vfo"] = Hamlib.rig_strvfo(tx_vfo)
        except Exception:
            data["split"] = "N/A"

    # --- RIT ------------------------------------------------------------------
    if want("rit"):
        rit_token = resolve_func_token("RIT")
        rit_func_supported, rit_func_on = read_func_state(rig, rit_token)
        rit_supported, rit_hz = read_rit_hz(rig)

        # Some backends leak a small constant offset even with RIT off.
        if abs(rit_hz) < 100:
            rit_hz = 0

        if rit_func_supported:
            if rit_func_on:
                if rit_supported:
                    data["rit_enabled"] = True
                    data["rit_hz"] = rit_hz
                else:
                    data["rit"] = "ON"
            else:
                data["rit_enabled"] = False
                data["rit_hz"] = 0
        elif rit_supported:
            data["rit_enabled"] = rit_hz != 0
            data["rit_hz"] = rit_hz
        else:
            data["rit"] = "N/A"

    # --- RF power output level -----------------------------------------------
    # NOTE: The FT-818 CAT protocol has no "read RF power" command.
    # Hamlib returns 0.0 for this level; it cannot be polled reliably.
    if want("rfpower"):
        try:
            rf = rig.get_level_f(Hamlib.RIG_LEVEL_RFPOWER)
            if rf > 0:
                data["rf_power_pct"] = round(rf * 100, 1)
                data["rf_power_w"] = round(rf * 5.0, 2)
            else:
                data["rf_power"] = "N/A (not readable via FT-818 CAT)"
        except Exception as exc:
            data["rf_power"] = f"ERR: {exc}"

    # --- Attenuator -----------------------------------------------------------
    # RIG_LEVEL_ATT returns attenuation in dB; 0 = ATT off, 6 = 6 dB on FT-818
    if want("att"):
        att_func_token = resolve_func_token("ATT")
        att_func_supported, att_func_on = read_func_state(rig, att_func_token)

        att_level_token = resolve_level_token("ATT")
        att_level_supported, att_db = read_level_i_value(rig, att_level_token)

        if att_func_supported:
            if att_level_supported and att_db > 0:
                data["att"] = f"ON ({att_db} dB)" if att_func_on else "OFF"
            else:
                data["att"] = "ON" if att_func_on else "OFF"
        elif att_level_supported:
            data["att"] = "OFF" if att_db <= 0 else f"ON ({att_db} dB)"
        else:
            data["att"] = "N/A"

    # --- IPO (preamp / direct input) ------------------------------------------
    # RIG_LEVEL_PREAMP returns preamp gain in dB.
    # 0 = IPO active (preamp bypassed), non-zero = preamp on.
    if want("ipo"):
        ipo_token = resolve_func_token("IPO")
        preamp_func_token = resolve_func_token("PREAMP")
        ipo_supported, ipo_on = read_func_state(rig, ipo_token)
        preamp_func_supported, preamp_on = read_func_state(rig, preamp_func_token)

        preamp_level_token = resolve_level_token("PREAMP")
        preamp_level_supported, preamp_db = read_level_i_value(rig, preamp_level_token)

        if ipo_supported:
            data["ipo"] = "ON" if ipo_on else "OFF"
        elif preamp_func_supported:
            data["ipo"] = "OFF" if preamp_on else "ON"
        elif preamp_level_supported:
            data["ipo"] = "ON" if preamp_db <= 0 else "OFF"
        else:
            data["ipo"] = "N/A"

    # --- Break-in -------------------------------------------------------------
    # Try both BKIN and FBKIN tokens; some Hamlib versions expose constants,
    # others only expose parser helpers.
    if want("breakin"):
        fbkin_token = resolve_func_token("FBKIN")
        bkin_token = resolve_func_token("BKIN")

        fbkin_supported, fbkin_on = read_func_state(rig, fbkin_token)
        bkin_supported, bkin_on = read_func_state(rig, bkin_token)

        if not fbkin_supported and not bkin_supported:
            data["breakin"] = "N/A (unsupported by this Hamlib build)"
        elif fbkin_on:
            data["breakin"] = "FULL"
        elif bkin_on:
            data["breakin"] = "ON"
        elif fbkin_supported or bkin_supported:
            data["breakin"] = "OFF"
        else:
            data["breakin"] = "N/A"

    # --- Menu 21 / CW speed (WPM) --------------------------------------------
    # Keyer TYPE (iambic A/B, bug, etc.) is not accessible via FT-818 CAT.
    # Menu 21 value maps to KEYSPD when the backend supports reading it.
    if want("cw_speed") or want("keyspd"):
        keyspd_token = resolve_level_token("KEYSPD")
        if not level_read_supported(rig, keyspd_token):
            data["cw_speed"] = "N/A (unsupported by this Hamlib build)"
        else:
            try:
                wpm = rig.get_level_i(keyspd_token)
                if isinstance(wpm, int) and wpm > 0:
                    data["cw_speed"] = f"{wpm} WPM"
                else:
                    data["cw_speed"] = "N/A"
            except Exception:
                data["cw_speed"] = "N/A"

    # --- Antenna selection ----------------------------------------------------
    # FT-818 Menu 07 (front/rear) is often not exposed via CAT. If Hamlib
    # backend supports get_ant, report it; otherwise show N/A.
    if want("antenna"):
        get_ant = getattr(rig, "get_ant", None)
        if not callable(get_ant):
            data["antenna"] = "N/A (not readable via FT-818 CAT)"
        else:
            try:
                try:
                    ant_result = get_ant(Hamlib.RIG_VFO_CURR)
                except TypeError:
                    ant_result = get_ant()
                ant_str = decode_antenna(ant_result)
                ant_upper = ant_str.upper()
                if "FRONT" in ant_upper:
                    data["antenna"] = "FRONT"
                elif "REAR" in ant_upper or "RXANT" in ant_upper:
                    data["antenna"] = "REAR"
                else:
                    data["antenna"] = ant_str
            except Exception:
                data["antenna"] = "N/A (not readable via FT-818 CAT)"

    return data


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------

def print_status(data: dict) -> None:
    sep = "=" * 52
    print(f"\n{sep}")
    print(f"  FT-818  [{data.get('timestamp', '')}]")
    print(sep)

    def row(label: str, key: str, fmt: str = "{}") -> None:
        if key in data:
            print(f"  {label:<14}: {fmt.format(data[key])}")

    if "vfo" in data:
        print(f"  {'VFO':<14}: {data['vfo']}")

    if "frequency_mhz" in data:
        print(
            f"  {'Frequency':<14}: {data['frequency_mhz']:.6f} MHz"
            f"  [{data.get('band', '')}]"
        )

    row("Band", "band")

    row("Mode", "mode")
    row("Filter", "filter")

    if "smeter" in data:
        db_str = f"  ({data.get('smeter_db', '')} dB)" if "smeter_db" in data else ""
        print(f"  {'S-Meter':<14}: {data['smeter']}{db_str}")

    row("PTT", "ptt")

    if "split" in data:
        split_str = data["split"]
        if data.get("split_tx_vfo"):
            split_str += f"  (TX: {data['split_tx_vfo']})"
        print(f"  {'Split':<14}: {split_str}")

    if "rit" in data:
        print(f"  {'RIT':<14}: {data['rit']}")
    elif "rit_hz" in data:
        rit_str = f"{data['rit_hz']:+d} Hz" if data.get("rit_enabled") else "OFF"
        print(f"  {'RIT':<14}: {rit_str}")

    if "rf_power_pct" in data:
        print(
            f"  {'RF Power':<14}: {data['rf_power_pct']}%"
            f"  (~{data.get('rf_power_w', '?')} W)"
        )
    elif "rf_power" in data and not data["rf_power"].startswith("N/A"):
        print(f"  {'RF Power':<14}: {data['rf_power']}")

    row("ATT", "att")
    row("IPO", "ipo")
    row("Break-in", "breakin")
    row("Antenna", "antenna")

    if "cw_speed" in data:
        print(f"  {'CW Speed':<14}: {data['cw_speed']}")

    print(sep)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def build_rig(radio_cfg: dict) -> "Hamlib.Rig":
    Hamlib.rig_set_debug(Hamlib.RIG_DEBUG_NONE)

    model = radio_cfg.get("model", Hamlib.RIG_MODEL_FT817)
    rig = Hamlib.Rig(model)

    rig.state.rigport.pathname = radio_cfg.get("port", "/dev/ttyUSB0")
    rig.state.rigport.parm.serial.rate = radio_cfg.get("baud_rate", 9600)
    rig.state.rigport.parm.serial.data_bits = radio_cfg.get("data_bits", 8)
    rig.state.rigport.parm.serial.stop_bits = radio_cfg.get("stop_bits", 2)

    parity_map = {
        "None": Hamlib.RIG_PARITY_NONE,
        "Even": Hamlib.RIG_PARITY_EVEN,
        "Odd":  Hamlib.RIG_PARITY_ODD,
    }
    rig.state.rigport.parm.serial.parity = parity_map.get(
        radio_cfg.get("parity", "None"), Hamlib.RIG_PARITY_NONE
    )

    handshake_map = {
        "None":    Hamlib.RIG_HANDSHAKE_NONE,
        "RTSCTS":  Hamlib.RIG_HANDSHAKE_HARDWARE,
        "XONXOFF": Hamlib.RIG_HANDSHAKE_XONXOFF,
    }
    rig.state.rigport.parm.serial.handshake = handshake_map.get(
        radio_cfg.get("handshake", "None"), Hamlib.RIG_HANDSHAKE_NONE
    )

    return rig


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Poll Yaesu FT-818 status via hamlib",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-c", "--config",
        default=DEFAULT_CONFIG,
        help=f"Path to JSON config file (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Poll once and exit",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print each poll result as JSON instead of formatted text",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    radio_cfg = config.get("radio", {})
    polling_cfg = config.get("polling", {})
    enabled_fields = polling_cfg.get("enabled_fields", [])
    interval = polling_cfg.get("interval_seconds", 2.0)
    filter_widths = config.get("filter_widths", {})

    rig = build_rig(radio_cfg)

    try:
        rig.open()
    except Exception as exc:
        print(f"ERROR: Failed to open rig: {exc}")
        sys.exit(1)

    print(
        f"Connected to FT-818  port={radio_cfg.get('port')}  "
        f"baud={radio_cfg.get('baud_rate')}  "
        f"poll every {interval}s  (Ctrl-C to stop)"
    )

    try:
        while True:
            data = poll_radio(rig, enabled_fields, filter_widths)
            if args.json:
                print(json.dumps(data, indent=2))
            else:
                print_status(data)
            if args.once:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        rig.close()


if __name__ == "__main__":
    main()
