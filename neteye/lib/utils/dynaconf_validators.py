from dynaconf import Validator

# Centralized defaults for timeouts/keepalive.
DEFAULTS = {
    # Netmiko
    "NETMIKO_READ_TIMEOUT": 10,
    "NETMIKO_CONN_TIMEOUT": 5,
    "NETMIKO_AUTH_TIMEOUT": 5,
    "NETMIKO_BANNER_TIMEOUT": 5,
    "NETMIKO_KEEPALIVE": 10,
    # Scrapli
    "SCRAPLI_TIMEOUT_SOCKET": 10,
    "SCRAPLI_TIMEOUT_TRANSPORT": 10,
    "SCRAPLI_TIMEOUT_OPS": 10,
    # Napalm
    "NAPALM_TIMEOUT": 10,
    # Connection pool
    "CONNECTION_POOL_IS_ALIVE_TIMEOUT": 2,
}

HISTORY_VALIDATORS = [
    "COMMAND_HISTORY_MAX_RECORDS",
    "NODE_HISTORY_MAX_RECORDS",
    "INTERFACE_HISTORY_MAX_RECORDS",
    "SERIAL_HISTORY_MAX_RECORDS",
    "CABLE_HISTORY_MAX_RECORDS",
    "ARP_ENTRY_HISTORY_MAX_RECORDS",
]

INSECURE_SECRET_KEYS = {"secret key", "changeme", "dev", "development", "test", ""}

validators = [
    # Flask: only reject well-known insecure defaults in production
    Validator(
        "SECRET_KEY", must_exist=True,
        condition=lambda v: v not in INSECURE_SECRET_KEYS,
        messages={"condition": "SECRET_KEY must be set to a secure random value"},
        when=Validator("ENV_FOR_DYNACONF", eq="production"),
    ),
    # Node credentials: dedicated encryption key for SSH username/password/enable at rest.
    # Kept separate from SECRET_KEY so rotating session/CSRF signing never breaks decryption
    # of stored device credentials.
    Validator(
        "NODE_CREDENTIAL_KEY", must_exist=True,
        condition=lambda v: v not in INSECURE_SECRET_KEYS,
        messages={"condition": "NODE_CREDENTIAL_KEY must be set to a secure random value"},
        when=Validator("ENV_FOR_DYNACONF", eq="production"),
    ),
    # Netmiko
    Validator("NETMIKO_READ_TIMEOUT", is_type_of=int, gt=0, default=DEFAULTS["NETMIKO_READ_TIMEOUT"]),
    Validator("NETMIKO_CONN_TIMEOUT", is_type_of=int, gt=0, default=DEFAULTS["NETMIKO_CONN_TIMEOUT"]),
    Validator("NETMIKO_AUTH_TIMEOUT", is_type_of=int, gt=0, default=DEFAULTS["NETMIKO_AUTH_TIMEOUT"]),
    Validator("NETMIKO_BANNER_TIMEOUT", is_type_of=int, gt=0, default=DEFAULTS["NETMIKO_BANNER_TIMEOUT"]),
    Validator("NETMIKO_KEEPALIVE", is_type_of=int, gte=0, default=DEFAULTS["NETMIKO_KEEPALIVE"]),
    # Scrapli
    Validator("SCRAPLI_TIMEOUT_SOCKET", is_type_of=int, gt=0, default=DEFAULTS["SCRAPLI_TIMEOUT_SOCKET"]),
    Validator("SCRAPLI_TIMEOUT_TRANSPORT", is_type_of=int, gt=0, default=DEFAULTS["SCRAPLI_TIMEOUT_TRANSPORT"]),
    Validator("SCRAPLI_TIMEOUT_OPS", is_type_of=int, gt=0, default=DEFAULTS["SCRAPLI_TIMEOUT_OPS"]),
    # Napalm
    Validator("NAPALM_TIMEOUT", is_type_of=int, gt=0, default=DEFAULTS["NAPALM_TIMEOUT"]),
    # Connection pool
    Validator(
        "CONNECTION_POOL_IS_ALIVE_TIMEOUT", is_type_of=int, gt=0,
        default=DEFAULTS["CONNECTION_POOL_IS_ALIVE_TIMEOUT"],
    ),
    # Autodetect
    Validator("AUTO_DETECT_DEVICE_TYPES", is_type_of=list, default=[]),
    # Deny command regexps: the keys and regexps are checked by DenyCommandRegexps
    # in neteye/extensions.py, which can name the failing entry.
    Validator("DENY_COMMAND_REGEXPS", is_type_of=dict, default={}),
    # History: If specific limits are provided, validate them as non-negative integers.
    # Note: Do not set 'required' or 'must_exist' here; we only validate when keys exist.
    *[Validator(history_validator, is_type_of=int, gte=0) for history_validator in HISTORY_VALIDATORS],
]
