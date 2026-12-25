"""What is playing on a Psycho TV."""

from datetime import datetime
import hashlib
import logging
from typing import Any, override

from homeassistant.components.media_player import (
    DOMAIN as MEDIA_PLAYER_DOMAIN,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_OFF
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .cards import translated_error
from .client import MAX_ART_BYTES, PsychoTvError
from .const import CONF_HA_URL, CONF_MEDIA_PLAYER
from .coordinator import Playing, PsychoTvConfigEntry, PsychoTvCoordinator
from .covers import async_fetch_cover, is_usable_cover
from .entity import PsychoTvEntity

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1

_LOCAL_ART = "local:"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PsychoTvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the media player."""
    async_add_entities(
        [
            PsychoTvMediaPlayer(
                entry.runtime_data.coordinator, entry.options.get(CONF_MEDIA_PLAYER)
            )
        ]
    )


class PsychoTvMediaPlayer(PsychoTvEntity, MediaPlayerEntity):
    """Shows and controls what is playing."""

    _attr_device_class = MediaPlayerDeviceClass.TV
    _attr_name = None

    def __init__(
        self, coordinator: PsychoTvCoordinator, power_player: str | None
    ) -> None:
        """Set up the media player.

        Args:
            coordinator: The TV.
            power_player: The media player that can turn this TV off.
        """
        super().__init__(coordinator, None)
        self._power_player = power_player
        # The last cover: its name or address, the picture and the type.
        self._art: tuple[str, bytes, str] | None = None

    @property
    def _playing(self) -> Playing:
        """Return what is playing."""
        return self.coordinator.data.playing

    @property
    def _own_url(self) -> str:
        """Return the address of Home Assistant that the TV knows."""
        url: str = self.coordinator.config_entry.data[CONF_HA_URL]
        return url

    @property
    @override
    def available(self) -> bool:
        """A TV that went off and doesn't answer after that is just off."""
        data = self.coordinator.data
        return data.online or data.screen_on is False

    @property
    @override
    def state(self) -> MediaPlayerState:
        """Return the state."""
        # None: it didn't say. Then what is playing is all there is to go by.
        if self.coordinator.data.screen_on is False:
            return MediaPlayerState.OFF
        return MediaPlayerState(self._playing.state)

    @property
    @override
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Return only what works right now."""
        features = MediaPlayerEntityFeature(0)
        if self._power_player:
            # Also when it is off already, or "good night" ends with an error.
            features |= MediaPlayerEntityFeature.TURN_OFF
        if self.state is MediaPlayerState.OFF:
            return features
        playing = self._playing
        if playing.state == "idle":
            return features
        features |= (
            MediaPlayerEntityFeature.PLAY
            | MediaPlayerEntityFeature.PAUSE
            | MediaPlayerEntityFeature.STOP
        )
        if playing.can_seek:
            features |= MediaPlayerEntityFeature.SEEK
        if playing.can_next:
            features |= MediaPlayerEntityFeature.NEXT_TRACK
        if playing.can_previous:
            features |= MediaPlayerEntityFeature.PREVIOUS_TRACK
        return features

    @property
    @override
    def app_id(self) -> str | None:
        """Return the package of the app."""
        return self._playing.app or None

    @property
    @override
    def app_name(self) -> str | None:
        """Return the name of the app."""
        return self._playing.app_name or None

    @property
    @override
    def media_title(self) -> str | None:
        """Return the title."""
        return self._playing.title or None

    @property
    @override
    def media_artist(self) -> str | None:
        """Return the artist."""
        return self._playing.artist or None

    @property
    @override
    def media_album_name(self) -> str | None:
        """Return the album."""
        return self._playing.album or None

    @property
    @override
    def media_duration(self) -> int | None:
        """Return the length in seconds."""
        return self._playing.duration

    @property
    @override
    def media_position(self) -> int | None:
        """Return the position in seconds."""
        return self._playing.position

    @property
    @override
    def media_position_updated_at(self) -> datetime | None:
        """Return when the position was right."""
        return self._playing.position_at

    @property
    @override
    def media_image_url(self) -> str | None:
        """Return the address of the cover, when it is not on the TV."""
        image = self._playing.image
        return image if is_usable_cover(self.hass, image, self._own_url) else None

    @property
    @override
    def media_image_hash(self) -> str | None:
        """Return something that changes with the cover."""
        image = self._playing.image
        if not image.startswith(_LOCAL_ART) and self.media_image_url is None:
            return None
        return hashlib.sha256(image.encode()).hexdigest()[:16]

    @override
    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        """Return the cover, from the TV when it is there. Each is fetched once."""
        image = self._playing.image
        if self._art and self._art[0] == image:
            return self._art[1:]
        if image.startswith(_LOCAL_ART):
            try:
                content = await self.coordinator.async_send(
                    "GET", "/art.jpg", limit=MAX_ART_BYTES
                )
            except PsychoTvError as err:
                _LOGGER.debug("No cover: %s", err)
                return None, None
            cover = (content, "image/jpeg")
        elif fetched := await async_fetch_cover(self.hass, image, self._own_url):
            cover = fetched
        else:
            return None, None
        self._art = (image, *cover)
        return cover

    @override
    async def async_turn_off(self) -> None:
        """Turn the TV off through the other media player."""
        if self.state is MediaPlayerState.OFF:
            return
        await self.hass.services.async_call(
            MEDIA_PLAYER_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: self._power_player},
            blocking=True,
            context=self._context,
        )

    @override
    async def async_media_play(self) -> None:
        """Play."""
        await self._async_control("play")

    @override
    async def async_media_pause(self) -> None:
        """Pause."""
        await self._async_control("pause")

    @override
    async def async_media_stop(self) -> None:
        """Stop."""
        await self._async_control("stop")

    @override
    async def async_media_next_track(self) -> None:
        """Go to the next one."""
        await self._async_control("next")

    @override
    async def async_media_previous_track(self) -> None:
        """Go to the previous one."""
        await self._async_control("previous")

    @override
    async def async_media_seek(self, position: float) -> None:
        """Go to a position."""
        await self._async_control("seek", position=int(position))

    async def _async_control(self, action: str, **options: Any) -> None:
        """Send a playback command. The TV tells us what came of it."""
        try:
            await self.coordinator.async_send(
                "POST", "/media", {"action": action, **options}
            )
        except PsychoTvError as err:
            raise translated_error(err, self.coordinator.data.name) from err
