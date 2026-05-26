import time
import os
from PIL import Image, ImageDraw, ImageFont
from lib import epd2in7_V2
from radio import Radio

class RadioDisplay:
    FULL_REFRESH_MIN_INTERVAL_SECONDS = 3.0
    PARTIAL_REFRESH_MIN_INTERVAL_SECONDS = 0.5

    font_dir = os.path.join(os.path.dirname(__file__), 'fonts')
    font16 = ImageFont.truetype(os.path.join(font_dir, 'Audiowide-Regular.ttf'), 16)
    font36 = ImageFont.truetype(os.path.join(font_dir, 'Audiowide-Regular.ttf'), 36)
    # font24 = ImageFont.truetype(os.path.join(font_dir, 'Audiowide-Regular.ttf'), 24)
    font48 = ImageFont.truetype(os.path.join(font_dir, 'Audiowide-Regular.ttf'), 48)
    font64 = ImageFont.truetype(os.path.join(font_dir, 'Audiowide-Regular.ttf'), 64)
    font96 = ImageFont.truetype(os.path.join(font_dir, 'Audiowide-Regular.ttf'), 96)
    # font = ImageFont.truetype(os.path.join(font_dir, 'Orbitron-VariableFont_wght.ttf'), 36)
    # font = ImageFont.truetype(os.path.join(font_dir, 'ShareTechMono-Regular.ttf'), 36)
    # font = ImageFont.load_default()

    BLACK = 0
    DARK_GRAY = 128
    LIGHT_GRAY = 192
    WHITE = 255

    INACTIVITY_FULL_REFRESH_SECONDS = 5.0

    def __init__(self, radio: Radio, epd: epd2in7_V2.EPD):
        self.radio = radio
        self.epd = epd
        self._last_full_refresh = 0.0
        self._last_partial_refresh = 0.0
        self._pending_refresh = False
        self._full_refresh_pending = True
        self._last_render_state = None
        self._dirty_partial_count = 0
        self._last_activity_at = time.monotonic()
        # self.radio.add_observer(self.update_display_bw)
        self.radio.add_observer(self.update_display)
        # print the panel height and width -- 264 x 176
        # print(f"Panel Height: {self.epd.height}, Panel Width: {self.epd.width}")

    # portrait mode
    def print_text(self, text: str) -> None:
        image = Image.new('L', (self.epd.width, self.epd.height), self.WHITE)
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default()
        draw.text((10, 10), text, font=font, fill=0)
        self.epd.display_4Gray(self.epd.getbuffer_4Gray(image))

    # landscape mode
    def update_display(self) -> None:
        self._pending_refresh = True
        self._last_activity_at = time.monotonic()
        self.maybe_refresh()

    def maybe_refresh(self) -> None:
        now = time.monotonic()

        # Auto full refresh after inactivity if dirty partial updates exist.
        if (
            not self._full_refresh_pending
            and self._dirty_partial_count >= 2
            and now - self._last_activity_at >= self.INACTIVITY_FULL_REFRESH_SECONDS
        ):
            self._full_refresh_pending = True
            self._pending_refresh = True

        if not self._pending_refresh:
            return

        current_state = self.radio.get_state()

        if self._last_render_state is None:
            self._full_refresh_pending = True

        if self._full_refresh_pending:
            if now - self._last_full_refresh < self.FULL_REFRESH_MIN_INTERVAL_SECONDS:
                return
            self._draw_full(current_state)
            self._last_full_refresh = now
            self._pending_refresh = False
            self._full_refresh_pending = False
            self._dirty_partial_count = 0
            self._last_render_state = dict(current_state)
            return

        if now - self._last_partial_refresh < self.PARTIAL_REFRESH_MIN_INTERVAL_SECONDS:
            return

        self._draw_partial(current_state)
        self._last_partial_refresh = now
        self._pending_refresh = False
        self._dirty_partial_count += 1
        self._last_render_state = dict(current_state)

    def force_full_refresh(self, immediate: bool = False) -> None:
        if immediate:
            self._last_full_refresh = 0.0
        self._full_refresh_pending = True
        self._pending_refresh = True
        self.maybe_refresh()

    def _build_layout_image(self, state: dict):
        himage = Image.new('1', (self.epd.height, self.epd.width), self.WHITE)
        draw = ImageDraw.Draw(himage)

        # Explicitly clear text bands to minimize ghosting on partial updates.
        draw.rectangle((0, 0, self.epd.height, 30), fill=self.WHITE)
        draw.rectangle((0, 30, self.epd.height, 82), fill=self.WHITE)
        draw.rectangle((0, 84, self.epd.height, 130), fill=self.WHITE)
        draw.rectangle((0, 132, self.epd.height, 170), fill=self.WHITE)

        # top little status bar
        text = f"{state['band']} {state['mode']}"
        draw.text((5, 10), text, font=self.font16, fill=self.BLACK)

        # Keep frequency in MHz and sized to fit the 264x176 landscape canvas.
        freq_mhz = state.get('frequency', 0.0)
        text = f"{freq_mhz:0.5f}"
        draw.text((8, 34), text, font=self.font36, fill=self.BLACK)

        status_line = f"STEP:{state.get('tuning_step_mhz', 0.0005) * 1_000_000:.0f} Hz"
        draw.text((5, 90), f"{status_line:<32}", font=self.font16, fill=self.BLACK)

        filter_text = f"FLT:{state.get('filter', 'N/A')}"
        draw.text((5, 110), f"{filter_text:<32}", font=self.font16, fill=self.BLACK)

        message = state.get('status_message', '')
        draw.text((5, 140), f"{message[:34]:<34}", font=self.font16, fill=self.BLACK)

        return himage

    def _draw_full(self, state: dict) -> None:
        # Build a full base image so subsequent partial updates are stable.
        self.epd.init()
        himage = self._build_layout_image(state)
        self.epd.display_Base(self.epd.getbuffer(himage))
        self.epd.sleep()

    def _draw_partial(self, state: dict) -> None:
        self.epd.init()
        himage = self._build_layout_image(state)
        # Use partial update command path and keep region full-panel for now.
        self.epd.display_Partial(
            self.epd.getbuffer(himage),
            0,
            0,
            self.epd.width,
            self.epd.height,
        )
        self.epd.sleep()

    # TODO a partial refresh of the screen for just the Frequency
    
    def Splash(self) -> None:
        self.epd.Init_4Gray()
        himage = Image.new('L', (self.epd.height, self.epd.width), self.WHITE) #255 : clear the frame
        draw = ImageDraw.Draw(himage)
        draw.text((10, -20), "QRP", font=self.font96, fill=self.BLACK)
        draw.text((10, 80), "Power!", font=self.font64, fill=self.LIGHT_GRAY)
        self.epd.display_4Gray(self.epd.getbuffer_4Gray(himage))

        time.sleep(2)
        self.epd.Clear()
        self._last_full_refresh = time.monotonic()
        self._full_refresh_pending = True
        self._pending_refresh = True

    def QRT(self) -> None:
        self.epd.init_Fast()  # Wake up the display
        himage = Image.new('1', (self.epd.height, self.epd.width), self.WHITE) #255 : clear the frame
        draw = ImageDraw.Draw(himage) 
        draw.text((5,28), "QRT!", font=self.font96, fill=self.BLACK)
        self.epd.display_Fast(self.epd.getbuffer(himage))

        time.sleep(0.5)

    def clear(self) -> None:
        self.epd.Clear()
        self._last_full_refresh = time.monotonic()

    def clearSleep(self) -> None:
        self.epd.Clear()        # Clear display first
        time.sleep(0.2)         # Brief pause to ensure clear completes
        self.epd.sleep()        # Enter sleep mode

# 255 = white
# 192 = light gray
# 128 = dark gray
# 0 = black