"""Mira Account: sign-in with a device token, and the Mira AI provider's account side.

- :mod:`.store` keeps the token (``<MIRA_HOME>/auth/mira-account.json``) and
  pins the hosts it may be sent to.
- :mod:`.device_flow` signs in (RFC 8628 device flow against the account service).
- :mod:`.client` calls the account API with the token and caches ``/api/me``.
- :mod:`.api` exposes all of it to the desktop UI under ``/api/account``.

The wire shapes are fixed by the interface contract in the mira-account repo
(``docs/contract.md``).
"""
