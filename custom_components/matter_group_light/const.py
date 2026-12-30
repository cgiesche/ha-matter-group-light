"""Constants."""

DOMAIN = "matter_group_light"

# config entry data
CONF_GROUP_ID = "group_id"
CONF_KEY_SET_ID = "key_set_id"
CONF_EPOCH_KEY = "epoch_key"
CONF_GROUP_NAME = "group_name"
CONF_PROVISIONED = "provisioned"  # members that hold the group, as "node/endpoint"

# config entry options
CONF_LIGHTS = "lights"
CONF_MEMBERS = "members"  # members the user chose, as "node/endpoint"
CONF_INTERFACE = "interface"
INTERFACE_AUTO = "auto"

ISSUE_NOT_SET_UP = "not_set_up"
ISSUE_CLEANUP = "cleanup_failed"
