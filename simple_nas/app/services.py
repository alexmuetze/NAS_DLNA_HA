"""Which services offer a share: SMB, WebDAV, FTP, DLNA - ticked per share in the share dialog.

Shares without the field get the defaults, so nothing changes for existing setups: SMB and WebDAV
on, as before. FTP is unencrypted and DLNA is read-only without authentication on the LAN, so both
only offer the shares they are explicitly ticked for.
"""

DEFAULTS = {"smb": True, "webdav": True, "ftp": False, "dlna": False}
SERVICES = tuple(DEFAULTS)


def share_services(share):
    saved = share.get("services")
    saved = saved if isinstance(saved, dict) else {}
    return {k: bool(saved.get(k, default)) for k, default in DEFAULTS.items()}


def offers(share, service):
    return share_services(share)[service]


def clean(value):
    """Request body -> stored dict; unknown keys dropped, missing ones get the defaults."""
    return share_services({"services": value})
