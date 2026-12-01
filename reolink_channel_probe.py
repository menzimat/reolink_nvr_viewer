
#!/usr/bin/env python3

"""
Read-only Reolink NVR API probe.

Investigates the OMVI 2i Ultra on NVR channel 9.

Tests:
- Original channel/device information
- Wide lens (view 0)
- Telephoto lens (view 1)
- Encoder configuration per view
- Zoom/focus and PTZ information per view
- PTZ presets and guard configuration

All requests are read-only.
"""

import json
import getpass
import sys
import urllib3

from pathlib import Path

import requests
from requests.exceptions import RequestException


NVR_HOST = "192.168.1.152"
NVR_HTTP_PORT = 80

CHANNEL = 8
RTSP_CHANNEL = CHANNEL + 1

OUTPUT_FILE = Path(__file__).resolve().parent / (
    "reolink_channel9_api_results.json"
)

TIMEOUT = 15

# Suppress warnings for the NVR's self-signed HTTPS certificate.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class ReolinkAPI:

    def __init__(self, host, port, username, password):
        self.host = host
        self.port = port
        self.username = username
        self.password = password

        self.session = requests.Session()
        self.session.verify = False

        self.token = None
        self.api_url = None

    def login(self):
        """Connect over HTTP first, then HTTPS."""

        endpoints = [
            f"http://{self.host}:{self.port}/cgi-bin/api.cgi",
            f"https://{self.host}:443/cgi-bin/api.cgi",
        ]

        payload = [{
            "cmd": "Login",
            "action": 0,
            "param": {
                "User": {
                    "userName": self.username,
                    "password": self.password,
                }
            },
        }]

        for url in endpoints:

            print(f"\nTrying endpoint: {url}")

            try:
                response = self.session.post(
                    url,
                    params={"cmd": "Login", "token": "null"},
                    json=payload,
                    timeout=TIMEOUT,
                )

                response.raise_for_status()
                result = response.json()

                token = (
                    result[0]
                    .get("value", {})
                    .get("Token", {})
                    .get("name")
                )

                if token:
                    self.token = token
                    self.api_url = url

                    print("Login successful.")
                    return True

                print(json.dumps(result, indent=2))

            except (
                RequestException,
                ValueError,
                IndexError,
                KeyError,
            ) as exc:
                print(f"Endpoint failed: {exc}")

        return False

    def command(self, command, channel=None, view=None):
        """
        Execute a read-only API command.

        The view selector is included inside param alongside channel.
        """

        params = {}

        if channel is not None:
            params["channel"] = channel

        if view is not None:
            params["view"] = view

        payload = [{
            "cmd": command,
            "action": 0,
            "param": params,
        }]

        request_info = {
            "cmd": command,
            "channel": channel,
            "view": view,
            "payload": payload,
        }

        try:
            response = self.session.post(
                self.api_url,
                params={
                    "cmd": command,
                    "token": self.token,
                },
                json=payload,
                timeout=TIMEOUT,
            )

            response.raise_for_status()

            return {
                "request": request_info,
                "response": response.json(),
            }

        except (RequestException, ValueError) as exc:
            return {
                "request": request_info,
                "error": str(exc),
            }

    def logout(self):

        if not self.token:
            return

        try:
            self.session.post(
                self.api_url,
                params={
                    "cmd": "Logout",
                    "token": self.token,
                },
                json=[{
                    "cmd": "Logout",
                    "action": 0,
                    "param": {},
                }],
                timeout=TIMEOUT,
            )

        except RequestException:
            pass

        self.session.close()


def main():

    print("=" * 70)
    print("Reolink OMVI 2i Ultra Dual-Lens API Investigation")
    print("=" * 70)

    username = input("NVR username [admin]: ").strip() or "admin"
    password = getpass.getpass("NVR password: ")

    api = ReolinkAPI(
        NVR_HOST,
        NVR_HTTP_PORT,
        username,
        password,
    )

    if not api.login():
        print("\nUnable to log in.")
        sys.exit(1)

    results = {
        "nvr": {
            "host": NVR_HOST,
            "http_port": NVR_HTTP_PORT,
        },
        "target": {
            "nvr_channel": CHANNEL,
            "rtsp_channel": RTSP_CHANNEL,
            "camera": "OMVI 2i Ultra",
        },
        "commands": {},
        "views": {},
    }

    general_commands = [
        "GetDevInfo",
        "GetAbility",
        "GetChannelstatus",
    ]

    channel_commands = [
        "GetChnTypeInfo",
        "GetEnc",
        "GetRtspUrl",
        "GetZoomFocus",
        "GetPtzCurPos",
        "GetPtzPreset",
        "GetPtzGuard",
    ]

    view_commands = [
        "GetEnc",
        "GetZoomFocus",
        "GetPtzCurPos",
        "GetPtzPreset",
        "GetPtzGuard",
    ]

    try:

        # -------------------------------------------------
        # Original NVR-level queries
        # -------------------------------------------------

        print("\n" + "=" * 70)
        print("GENERAL NVR INFORMATION")
        print("=" * 70)

        for command in general_commands:

            print(f"  {command}")

            result = api.command(command)

            results["commands"][command] = result

        # -------------------------------------------------
        # Original channel-level queries
        # -------------------------------------------------

        print("\n" + "=" * 70)
        print(f"CHANNEL {RTSP_CHANNEL} INFORMATION")
        print("=" * 70)

        for command in channel_commands:

            print(f"  {command}")

            result = api.command(
                command,
                channel=CHANNEL,
            )

            results["commands"][command] = result

        # -------------------------------------------------
        # Dual-lens investigation
        # -------------------------------------------------

        for view in (0, 1):

            view_name = (
                "wide"
                if view == 0
                else "telephoto"
            )

            print("\n" + "=" * 70)
            print(f"VIEW {view}: {view_name.upper()}")
            print("=" * 70)

            results["views"][f"view_{view}"] = {
                "view": view,
                "name": view_name,
                "commands": {},
            }

            for command in view_commands:

                print(f"  {command} (view={view})")

                result = api.command(
                    command,
                    channel=CHANNEL,
                    view=view,
                )

                results["views"][f"view_{view}"][
                    "commands"
                ][command] = result

                # Display response immediately.
                print(json.dumps(result, indent=2))

    finally:
        api.logout()

    # -------------------------------------------------
    # Save results
    # -------------------------------------------------

    OUTPUT_FILE.write_text(
        json.dumps(results, indent=2),
        encoding="utf-8",
    )

    print("\n" + "=" * 70)
    print("DUAL-LENS INVESTIGATION COMPLETE")
    print("=" * 70)

    print("\nResults summary:")

    for view_key, view_data in results["views"].items():

        print(f"\n{view_key}: {view_data['name']}")

        for command, result in view_data["commands"].items():

            response = result.get("response", [])

            if isinstance(response, list) and response:

                item = response[0]

                code = item.get("code", "unknown")

                print(f"  {command}: API code {code}")

            elif "error" in result:
                print(f"  {command}: REQUEST ERROR")

    print("\n" + "=" * 70)
    print(f"Results saved to: {OUTPUT_FILE}")
    print("=" * 70)


if __name__ == "__main__":
    main()

