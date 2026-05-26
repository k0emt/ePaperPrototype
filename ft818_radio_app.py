#!/usr/bin/env python3
"""FT-818 ePaper app entry point with button-driven Hamlib controls."""

import argparse
import time

import Hamlib

from button_state_manager import ButtonStateManager
from ft818_poller import (
    BAND_EDGES,
    build_rig,
    freq_to_band,
    load_config,
    poll_radio,
)
from lib import epd2in7_V2
from radio import Radio
from radio_command_handler import ButtonState, RadioCommandHandler
from radio_display import RadioDisplay


class FT818RigController:
    """Small write-capable wrapper around Hamlib for the FT-818 UI app."""

    def __init__(
        self,
        rig: "Hamlib.Rig",
        radio: Radio,
        filter_widths: dict,
        step_sizes_mhz: list,
        vfo_name: str = "VFOA",
    ):
        self.rig = rig
        self.radio = radio
        self.filter_widths = filter_widths or {}
        self.step_sizes_mhz = step_sizes_mhz or [0.0001, 0.0005, 0.0010]
        self.step_index = 0
        self.vfo_name = vfo_name
        self._last_valid_frequency_hz = None
        self._observed_passbands_by_mode = {}
        self._last_freq_hz_by_band = {}

        self.vfo_token = self._resolve_vfo_token(vfo_name)

        # Avoid observer-triggered redraw before splash/setup is complete.
        self.radio.tuning_step_mhz = self.current_step_mhz

    @property
    def current_step_mhz(self) -> float:
        return self.step_sizes_mhz[self.step_index]

    def _sanitize_token(self, token):
        if not isinstance(token, int):
            return None
        # Hamlib bindings can return 0 for unresolved/none tokens.
        if token <= 0:
            return None
        return token

    def _resolve_vfo_token(self, name: str):
        token = getattr(Hamlib, f"RIG_VFO_{name[-1]}", None) if name in ("VFOA", "VFOB") else None
        if token is not None:
            return token
        parse_vfo = getattr(Hamlib, "rig_parse_vfo", None)
        if callable(parse_vfo):
            try:
                parsed = parse_vfo(name)
                if isinstance(parsed, int) and parsed >= 0:
                    return parsed
            except Exception:
                pass
        return getattr(Hamlib, "RIG_VFO_CURR", None)

    def _active_vfo_token(self):
        get_vfo = getattr(self.rig, "get_vfo", None)
        if callable(get_vfo):
            try:
                token = get_vfo()
                if isinstance(token, int):
                    return token
            except Exception:
                pass
        return self.vfo_token

    def _is_plausible_frequency_hz(self, freq_hz: int) -> bool:
        # FT-818 coverage of interest: HF + 6m + 2m + 70cm.
        return 1_000_000 <= int(freq_hz) <= 500_000_000

    def _get_freq_hz(self) -> int:
        active_vfo = self._active_vfo_token()
        readers = (
            lambda: self.rig.get_freq(active_vfo),
            lambda: self.rig.get_freq(Hamlib.RIG_VFO_CURR),
            lambda: self.rig.get_freq(),
        )
        for reader in readers:
            try:
                freq_hz = int(reader())
                if self._is_plausible_frequency_hz(freq_hz):
                    self._last_valid_frequency_hz = freq_hz
                    return freq_hz
            except Exception:
                continue
        if self._last_valid_frequency_hz is not None:
            return self._last_valid_frequency_hz
        raise RuntimeError("Frequency read failed (no plausible CAT value)")

    def _get_mode(self):
        active_vfo = self._active_vfo_token()
        readers = (
            lambda: self.rig.get_mode(active_vfo),
            lambda: self.rig.get_mode(Hamlib.RIG_VFO_CURR),
            lambda: self.rig.get_mode(),
        )
        for reader in readers:
            try:
                mode, passband = reader()
                return mode, int(passband)
            except Exception:
                continue
        raise RuntimeError("Mode read failed")

    def _set_mode(self, mode: int, passband_hz: int):
        try:
            self.rig.set_mode(mode, passband_hz)
            read_mode, _ = self._get_mode()
            if int(read_mode) == int(mode):
                return
        except Exception:
            pass
        raise RuntimeError("Mode write failed")

    def _set_freq_hz(self, freq_hz: int):
        active_vfo = self._active_vfo_token()
        for writer in (
            lambda: self.rig.set_freq(active_vfo, freq_hz),
            lambda: self.rig.set_freq(Hamlib.RIG_VFO_CURR, freq_hz),
            lambda: self.rig.set_freq(freq_hz),
        ):
            try:
                writer()
                return
            except Exception:
                continue
        raise RuntimeError("Frequency write failed")

    def _record_observed_passband(self, mode_str: str, passband_hz: int) -> None:
        observed = self._observed_passbands_by_mode.setdefault(mode_str, set())
        observed.add(int(passband_hz))
        if len(observed) > 6:
            for value in sorted(observed)[1:-5]:
                observed.discard(value)

    def _classify_filter(self, mode_str: str, passband_hz: int, wide_hz: int, narrow_hz: int) -> str:
        observed = sorted(self._observed_passbands_by_mode.get(mode_str, set()))
        if len(observed) >= 2:
            low = int(observed[0])
            high = int(observed[-1])
            if abs(passband_hz - low) <= abs(passband_hz - high):
                return f"NARROW ({low} Hz)"
            return f"WIDE ({high} Hz)"

        if wide_hz and narrow_hz:
            # Do not assume wide_hz > narrow_hz; choose nearest configured width.
            if abs(passband_hz - narrow_hz) <= abs(passband_hz - wide_hz):
                return f"NARROW ({narrow_hz} Hz)"
            return f"WIDE ({wide_hz} Hz)"

        return f"{passband_hz} Hz"

    def _band_ranges(self):
        order = ["160m", "80m", "40m", "30m", "20m", "17m", "15m", "12m", "10m", "6m", "2m", "70cm"]
        ranges_by_name = {name: (low, high) for low, high, name in BAND_EDGES}
        return [(name, *ranges_by_name[name]) for name in order if name in ranges_by_name]

    def _fallback_change_band_by_frequency(self, direction: int, before_freq_hz: int | None = None) -> str:
        freq_hz = before_freq_hz if before_freq_hz is not None else self._get_freq_hz()
        band_ranges = self._band_ranges()
        if not band_ranges:
            raise RuntimeError("Band fallback unavailable")

        current_band = freq_to_band(freq_hz)
        current_index = 0
        for i, (name, _, _) in enumerate(band_ranges):
            if name == current_band:
                current_index = i
                break

        target_index = (current_index + direction) % len(band_ranges)
        target_name, target_low, target_high = band_ranges[target_index]

        if target_name in self._last_freq_hz_by_band:
            target_freq_hz = int(self._last_freq_hz_by_band[target_name])
        else:
            current_low = band_ranges[current_index][1]
            offset_hz = max(0, int(freq_hz) - int(current_low))
            target_width = max(1, int(target_high) - int(target_low))
            target_freq_hz = int(target_low) + min(offset_hz, target_width - 1)

        self._set_freq_hz(target_freq_hz)
        time.sleep(0.12)
        self.refresh_state()
        return f"Band {self.radio.current_band.value} {self.radio.frequency:.5f} MHz"

    def _change_band(self, direction: int) -> str:
        op_name = "RIG_OP_BAND_UP" if direction > 0 else "RIG_OP_BAND_DOWN"
        op_token = getattr(Hamlib, op_name, None)
        op_token = self._sanitize_token(op_token)

        active_vfo = self._active_vfo_token()
        before_band = self.radio.current_band
        before_freq_hz = None
        try:
            before_freq_hz = self._get_freq_hz()
        except Exception:
            pass

        writers = []
        if op_token is not None:
            has_vfo_op = getattr(self.rig, "has_vfo_op", None)
            supported = True
            if callable(has_vfo_op):
                try:
                    supported = bool(has_vfo_op(op_token))
                except Exception:
                    supported = True

            if supported:
                set_vfo_opt = getattr(self.rig, "set_vfo_opt", None)
                if callable(set_vfo_opt):
                    writers.append(lambda: set_vfo_opt(op_token))

                vfo_op = getattr(self.rig, "vfo_op", None)
                if callable(vfo_op):
                    writers.extend(
                        [
                            lambda: vfo_op(active_vfo, op_token),
                            lambda: vfo_op(Hamlib.RIG_VFO_CURR, op_token),
                        ]
                    )

        if not writers:
            return self._fallback_change_band_by_frequency(direction, before_freq_hz)

        last_error = None
        for writer in writers:
            try:
                writer()
                # Give CAT a brief moment so follow-up reads return the new band state.
                time.sleep(0.12)
                self.refresh_state()

                band_changed = self.radio.current_band != before_band
                freq_changed = False
                if before_freq_hz is not None:
                    now_freq_hz = int(round(self.radio.frequency * 1_000_000.0))
                    freq_changed = abs(now_freq_hz - before_freq_hz) >= 100

                if band_changed or freq_changed:
                    return f"Band {self.radio.current_band.value} {self.radio.frequency:.5f} MHz"
            except Exception as exc:
                last_error = exc

        if last_error is not None:
            return self._fallback_change_band_by_frequency(direction, before_freq_hz)
        return self._fallback_change_band_by_frequency(direction, before_freq_hz)

    def refresh_state(self):
        data = {}
        step_hz = int(round(self.current_step_mhz * 1_000_000.0))
        data["tuning_step_hz"] = step_hz
        print(f"[DBG] step={step_hz} Hz")
        freq_ok = False
        try:
            freq_hz = self._get_freq_hz()
            data["frequency_hz"] = freq_hz
            data["frequency_mhz"] = round(freq_hz / 1_000_000.0, 6)
            freq_ok = True
            print(f"[DBG] freq={freq_hz} Hz ({data['frequency_mhz']:.6f})")
        except Exception as exc:
            print(f"[DBG] freq read failed: {exc}")
            self.radio.set_status_message("CAT unsynced: check port/baud/CAT RATE")

        if freq_ok:
            try:
                mode, passband = self._get_mode()
                data["mode"] = Hamlib.rig_strrmode(mode)
                data["filter_hz"] = passband
                print(f"[DBG] mode={data['mode']}  passband={passband} Hz")
                cfg = self.filter_widths.get(data["mode"], {})
                wide_hz = int(cfg.get("wide", 0) or 0)
                narrow_hz = int(cfg.get("narrow", 0) or 0)
                self._record_observed_passband(data["mode"], int(passband))
                data["filter"] = self._classify_filter(data["mode"], int(passband), wide_hz, narrow_hz)
            except Exception as exc:
                print(f"[DBG] mode read failed: {exc}")

            # Reuse proven band/RIT parsing from poller.
            try:
                enrich = poll_radio(self.rig, ["band", "rit"], self.filter_widths)
                print(f"[DBG] enrich={enrich}")
                data.update(enrich)
            except Exception as exc:
                print(f"[DBG] poll_radio enrich failed: {exc}")

        if freq_ok and isinstance(data.get("band"), str):
            band_name = data.get("band")
            if band_name and band_name != "---":
                self._last_freq_hz_by_band[band_name] = int(data["frequency_hz"])

        print(f"[DBG] snapshot={data}")
        self.radio.update_from_snapshot(data)

    def cycle_step(self) -> float:
        self.step_index = (self.step_index + 1) % len(self.step_sizes_mhz)
        step = self.current_step_mhz
        self.radio.set_tuning_step(step)
        return step

    def tune_by_step(self, direction: int):
        try:
            freq_hz = self._get_freq_hz()
            delta_hz = int(round(self.current_step_mhz * 1_000_000.0)) * direction
            self._set_freq_hz(freq_hz + delta_hz)
            self.refresh_state()
        except Exception as exc:
            self.radio.set_status_message(f"Tune failed: {exc}")

    def band_up(self) -> str:
        try:
            return self._change_band(+1)
        except Exception as exc:
            return f"Band up failed: {exc}"

    def band_down(self) -> str:
        try:
            return self._change_band(-1)
        except Exception as exc:
            return f"Band down failed: {exc}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run FT-818 ePaper button app")
    parser.add_argument(
        "-c",
        "--config",
        default="ft818_config.json",
        help="Path to JSON config file (default: ft818_config.json)",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    radio_cfg = config.get("radio", {})
    polling_cfg = config.get("polling", {})
    app_cfg = config.get("ft818_app", {})

    rig = build_rig(radio_cfg)
    rig.open()

    radio = Radio()
    epd = epd2in7_V2.EPD()
    epd.Init_4Gray()

    display = RadioDisplay(radio, epd)
    display.FULL_REFRESH_MIN_INTERVAL_SECONDS = float(app_cfg.get("full_refresh_min_seconds", 3.0))
    display.PARTIAL_REFRESH_MIN_INTERVAL_SECONDS = float(app_cfg.get("partial_refresh_min_seconds", 0.5))

    step_sizes = app_cfg.get("step_sizes_mhz", [0.0001, 0.0005, 0.0010])
    controller = FT818RigController(
        rig=rig,
        radio=radio,
        filter_widths=config.get("filter_widths", {}),
        step_sizes_mhz=step_sizes,
        vfo_name=str(app_cfg.get("vfo", "VFOA")),
    )
    command_handler = RadioCommandHandler(radio, rig_controller=controller, display=display)
    button_manager = ButtonStateManager(app_cfg.get("button_pins", [5, 6, 13, 19]))

    poll_interval = float(polling_cfg.get("interval_seconds", 2.0))
    last_poll_at = 0.0

    display.Splash()
    controller.refresh_state()
    display.force_full_refresh(immediate=True)

    try:
        while True:
            button_states = button_manager.get_button_states()

            if all(button_states):
                display.QRT()
                break

            command_handler.handle_button_state(ButtonState(button_states))

            now = time.monotonic()
            if now - last_poll_at >= poll_interval:
                controller.refresh_state()
                last_poll_at = now

            display.maybe_refresh()
            time.sleep(0.05)
    finally:
        try:
            rig.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
