"""Constants for the Glowform integration."""

DOMAIN = "glowform"
VERSION = "0.5.0"
SIGNAL_UPDATE = "glowform_update"
PANEL_URL = "glowform"
STATIC_URL = "/glowform_static"
# Saved shows kept in Home Assistant. Saving the same effect for the same room again replaces it.
MAX_SHOWS = 12
# A baked show is small (one loop per light), but leave room for big rooms.
MAX_SHOW_BYTES = 15 * 1024 * 1024
LAMP_UPDATES_PER_SECOND = 1.0
# Music shows listen to Music Assistant through Sendspin (#354): the version Music Assistant 2.11 runs.
SENDSPIN_REQUIREMENT = "aiosendspin==14.0.0"
