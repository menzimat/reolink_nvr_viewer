
from onvif import ONVIFCamera
from getpass import getpass

IP = "192.168.1.152"
PORT = 8000

username = input("NVR username: ")
password = getpass("NVR password: ")

try:
    camera = ONVIFCamera(
        IP, PORT, username, password
    )

    # Device information
    device = camera.create_devicemgmt_service()

    info = device.GetDeviceInformation()

    print("\n=== DEVICE INFORMATION ===")
    print("Manufacturer:", info.Manufacturer)
    print("Model:", info.Model)
    print("Firmware:", info.FirmwareVersion)
    print("Serial:", info.SerialNumber)
    print("Hardware:", info.HardwareId)

    # Capabilities
    print("\n=== CAPABILITIES ===")

    capabilities = device.GetCapabilities(
        {"Category": "All"}
    )

    print(capabilities)

    # Media profiles
    media = camera.create_media_service()

    profiles = media.GetProfiles()

    print("\n=== MEDIA PROFILES ===")

    for profile in profiles:
        print("\nName:", profile.Name)
        print("Token:", profile.token)

        if profile.VideoSourceConfiguration:
            print(
                "Video source token:",
                profile.VideoSourceConfiguration.SourceToken
            )

        if profile.PTZConfiguration:
            print(
                "PTZ configuration:",
                profile.PTZConfiguration.Name
            )
        else:
            print("PTZ configuration: None")

    print("\n=== RTSP STREAM URLS ===")

    for profile in profiles:
        request = media.create_type("GetStreamUri")

        request.StreamSetup = {
            "Stream": "RTP-Unicast",
            "Transport": {
                "Protocol": "RTSP"
            }
        }

        request.ProfileToken = profile.token

        result = media.GetStreamUri(request)

        print(profile.Name, ":", result.Uri)

    
    from zeep.helpers import serialize_object
    
    # Actual video sources
    print("\n=== VIDEO SOURCES ===")
    
    sources = media.GetVideoSources()
    
    for source in sources:
        print(serialize_object(source))
    
    # PTZ service
    print("\n=== PTZ NODES ===")
    
    ptz = camera.create_ptz_service()
    
    nodes = ptz.GetNodes()
    
    for node in nodes:
        print(serialize_object(node))
    
    # PTZ configurations
    print("\n=== PTZ CONFIGURATIONS ===")
    
    configurations = ptz.GetConfigurations()
    
    for config in configurations:
        print(serialize_object(config))
    
    # Test PTZ status on channel 9
    print("\n=== CHANNEL 9 PTZ STATUS ===")
    
    try:
        status = ptz.GetStatus({
            "ProfileToken": "080"
        })
    
        print(serialize_object(status))
    
    except Exception as exc:
        print("PTZ status error:", repr(exc))


except Exception as exc:
    print("\nONVIF ERROR:", repr(exc))

