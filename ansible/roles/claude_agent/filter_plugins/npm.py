"""npm_integrity_checksum: an npm package's dist.integrity (sha512-<base64>) as get_url's checksum (sha512:<hex>)."""

import base64
import binascii

from ansible.errors import AnsibleFilterError


def npm_integrity_checksum(integrity):
    algorithm, _, digest = str(integrity or "").partition("-")
    try:
        raw = base64.b64decode(digest, validate=True)
    except binascii.Error as error:
        raise AnsibleFilterError(f"npm integrity isn't base64: {integrity!r}") from error
    if algorithm != "sha512" or len(raw) != 64:
        raise AnsibleFilterError(f"npm integrity isn't a sha512: {integrity!r}")
    return "sha512:" + raw.hex()


class FilterModule:
    def filters(self):
        return {"npm_integrity_checksum": npm_integrity_checksum}
