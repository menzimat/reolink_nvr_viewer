from wsdiscovery.discovery import ThreadedWSDiscovery as WSDiscovery
from wsdiscovery import QName

TYPES = [
    QName(
        "http://www.onvif.org/ver10/network/wsdl",
        "NetworkVideoTransmitter"
    ),
    QName(
        "http://www.onvif.org/ver10/device/wsdl",
        "Device"
    ),
]

wsd = WSDiscovery()

try:
    wsd.start()

    print("Searching for ONVIF devices...")

    # First try without a type restriction
    services = wsd.searchServices()

    print(f"\nUnfiltered results: {len(services)}")

    # Then try the two recognized ONVIF types
    for device_type in TYPES:
        print(f"\nSearching for: {device_type}")

        found = wsd.searchServices(types=[device_type])

        print(f"Found: {len(found)}")

        services.extend(found)

    # Display results
    seen = set()

    for service in services:
        addresses = service.getXAddrs() or []

        for address in addresses:
            if address in seen:
                continue

            seen.add(address)

            print("\n---------------------------")
            print("ONVIF Service:", address)
            print("Types:", service.getTypes())
            print("Scopes:", service.getScopes())

    print(f"\nUnique ONVIF services: {len(seen)}")

finally:
    wsd.stop()

