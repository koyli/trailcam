#!/usr/bin/env python3
import traceback
import shlex
import shutil
import socket
import os
import threading
import re
import requests
from requests.exceptions import HTTPError, ChunkedEncodingError, ConnectionError
import argparse


import asyncio
import sys
import platform
from bleak import BleakClient, BleakScanner, BleakCharacteristicNotFoundError

# Define the UUIDs based on your service/characteristic shorthand
# Note: Full 128-bit UUIDs are often required if these are custom
#SERVICE_UUID = 


async def g_e7(client):
    try:
        payload = "TCWAKEUP".encode('utf-8')
        CHAR_UUID    = "0000ffb1-0000-1000-8000-00805f9b34fb"
        
        print(f"Sending payload to {CHAR_UUID}...")
        # write_gatt_char sends data to the device
        await client.write_gatt_char(CHAR_UUID, payload)
        print("Payload sent successfully.")
    except BleakCharacteristicNotFoundError as e:
        await g_e8(client)
        
async def g_e8(client):
    payload = "AT+WAKEPULSE=10\r\n".encode('utf-8')
    CHAR_UUID    = "6e400004-b5a3-f393-e0a9-e50e24dcca9e"
    print(f"Sending payload to {CHAR_UUID}...")
    # write_gatt_char sends data to the device
    await client.write_gatt_char(CHAR_UUID, payload)
    
    print("Payload sent successfully.")

def scanner_kwargs(bt_local_id):
    """Platform-specific BleakScanner arguments.

    On macOS, CoreBluetooth hides the real Bluetooth MAC and reports a per-host
    UUID instead.  use_bdaddr asks bleak to resolve the real MAC, which we need
    both for matching -d by address and for deriving the camera's WiFi SSID."""
    if is_macos():
        return {"cb": {"use_bdaddr": True}}
    return {"bluez": {"adapter": bt_local_id}}


async def wake(client):
    """Send the BLE wake-up so the camera turns its WiFi on."""
    if client.name and client.name.endswith("G_E8"):
        await g_e8(client)
    else:
        await g_e7(client)


async def rewake(client, device_address, bt_local_id):
    """Wake the camera again.  The BLE link has usually dropped by the time we
    need this (long downloads), so reconnect if necessary."""
    if client.is_connected:
        await wake(client)
        return True
    print("Bluetooth link dropped - reconnecting to wake the camera...")
    handle = await BleakScanner.find_device_by_filter(
        lambda x, n : x.address.lower() == device_address.lower(), timeout=20.0,
        **scanner_kwargs(bt_local_id))
    if not handle:
        print("Could not find the camera over Bluetooth")
        return False
    async with BleakClient(handle, bluez = {"adapter" : bt_local_id}, timeout=30.0) as again:
        await wake(again)
    return True


async def scan(bt_local_id):
    print("Scanning bluetooth")
    devices = await BleakScanner.discover(timeout = 30, **scanner_kwargs(bt_local_id))
    print(f"\nFound {len(devices)} devices:")
    print("-" * 40)
    
    for device in devices:
        # Some devices don't broadcast a name, so we provide a default
        name = device.name if device.name else "Unknown/No Name"
        print(f"Address: {device.address} | Name: {name}")
    return devices;


async def run(bt_local_id, address, wifi_id, password):
    devices = await scan(bt_local_id)
    print(f"Searching for and connecting to {address}...")

    devices = filter(lambda x : (x.name and x.name.startswith(address)) or x.address.lower().startswith(address.lower()), devices)
    for device in devices:
        try:
            fresh_handle = await BleakScanner.find_device_by_filter(
                lambda x, n : x.address.lower() == device.address.lower(), timeout=20.0,
                **scanner_kwargs(bt_local_id))

            if not fresh_handle:
                print(f"Could not find device {device.address.lower()}" )
                continue
            async with BleakClient(fresh_handle, bluez = {"adapter" : bt_local_id}, timeout=30.0) as client:
                if client.is_connected:
                    addr = client.address
                    if is_macos() and not BT_MAC_RE.match(addr):
                        # use_bdaddr didn't resolve a MAC - fall back to system_profiler
                        addr = macos_bt_address_from_profiler(device.name)
                        if addr is None:
                            print("Unable to read BT address - cannot find WiFi without it on macOS")
                            continue

                    print(f"Connected to {address}")
                    name = client.name
                    print(f"name is {client.name}")

                    await wake(client)
                else:
                    print(f"Failed to connect to {address}")
                    continue

                if connect_to_cam_wifi(wifi_id, addr, password):
                    session = requests.Session()
                    adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=1)
                    session.mount('http://', adapter)
                    session.mount('http://', requests.adapters.HTTPAdapter(max_retries=requests.adapters.Retry(total=5, backoff_factor=.1))) # add this as chunked responses are quite unreliable with the device
                    # macOS hops back to a network with internet every few
                    # minutes; when it does, rejoin the camera and resume.
                    reconnects = 0
                    progress_mark = progress_bytes
                    while True:
                        result = process_images(session)
                        if result > 0:
                            continue
                        if result == 0 or camera_reachable():
                            break  # all done, or a real error rather than a lost link
                        if progress_bytes > progress_mark:
                            reconnects = 0   # still getting data between drops - keep going
                            progress_mark = progress_bytes
                        if reconnects >= MAX_RECONNECTS:
                            print(f"Lost camera WiFi {reconnects} times without progress - giving up")
                            break
                        reconnects += 1
                        print(f"Lost connection to camera WiFi - reconnecting ({reconnects}/{MAX_RECONNECTS})...")
                        try:
                            await rewake(client, device.address, bt_local_id)  # camera may have gone back to sleep
                        except Exception as e:
                            print(f"Could not wake camera over Bluetooth: {e}")
                        if not connect_to_cam_wifi(wifi_id, addr, password):
                            print("Could not rejoin camera WiFi")
                            break

        except Exception as e:
            print(f"An error occurred: {e}")
            print(traceback.print_exc())
        

import subprocess
import time
import sys

BT_MAC_RE = re.compile(r'^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$')

def macos_bt_address_from_profiler(name):
    """Fallback lookup of a device's real BT MAC from system_profiler (macOS)."""
    if not name:
        return None
    check = run_command("system_profiler SPBluetoothDataType")
    r = re.compile(fr'{re.escape(name)}:\s+Address: (\S+)', re.MULTILINE)
    m = r.search(check.stdout)
    return m.group(1) if m else None

def macos_wifi_interface(override=None):
    """Find the macOS Wi-Fi interface (usually en0), or use the -w override."""
    if override:
        return override
    result = run_command("networksetup -listallhardwareports")
    m = re.search(r'Hardware Port: (?:Wi-Fi|AirPort)\s*\nDevice: (\S+)', result.stdout)
    return m.group(1) if m else "en0"

def ping_cmd(host):
    # BSD ping's -W is in milliseconds; use -t (overall timeout, seconds) on macOS
    if is_macos():
        return f"ping -c 3 -t 6 {host}"
    return f"ping -c 3 -W 2 {host}"

def run_command(command):
    """Helper to run shell commands and return output."""
    result = subprocess.run(command, capture_output=True, text=True, shell=True)
    return result

def is_macos():
    """Check if the operating system is macOS."""
    return platform.system() == "Darwin"

def connect_to_cam_wifi_linux(device, cam_mac, password=None):
    """Connect to camera WiFi on Linux using nmcli."""
    device_string = f" ifname {device}" if device else ""

    print("Pause to enable Wi-Fi network activation...")
    time.sleep(10) 
    print("Scanning for Wi-Fi networks...")
    retry = 0
    while retry < 4:
        
    # Rescan to ensure the list is fresh
        run_command(f"nmcli device wifi rescan {device_string}")
        time.sleep(15) # Give the radio a moment to populate results

        # List available Wi-Fi SSIDs
        cmd = f"nmcli -t -f SSID device wifi list {device_string}"
        scan_result = run_command(cmd)
        if scan_result.returncode != 0:
            print(cmd)
            print(scan_result)
            print("Error: Could not scan for Wi-Fi. Is your Wi-Fi turned on?")
            return False

        # Split output into a list of SSIDs and filter for those starting with 'CAM'
        ssids = scan_result.stdout.strip().split('\n')
        target_ssid = next((s for s in ssids if s.startswith("CAM")), None)
        
        if not target_ssid:
            print(f"No Wi-Fi network starting with 'CAM' was found (retry {retry}).")
            print(scan_result.stdout)
        else:
            break
        retry += 1

    if not target_ssid:
        return False
    print(f"Found network: {target_ssid}. Attempting to connect...")

    # Construct the connection command
    if password:
        cmd = f"nmcli device wifi connect '{target_ssid}' password '{password}' {device_string}"
    else:
        cmd = f"nmcli device wifi connect '{target_ssid}' {device_string}"

    connect_result = run_command(cmd)

    if connect_result.returncode == 0:
        print(f"Successfully connected to {target_ssid}!")
        return True
    else:
        print(f"Failed to connect: {connect_result.stderr.strip()}")
        return False

def connect_to_cam_wifi_macos(device, cam_mac, password=None):
    """Connect to camera WiFi on macOS using networksetup.

    macOS no longer exposes scanned SSIDs to command line tools, so instead of
    scanning for 'CAM*' like on Linux, derive the SSID from the camera's BT MAC."""
    iface = macos_wifi_interface(device)
    print(f"Using Wi-Fi interface {iface}")

    print("Turning on WiFi...")
    wifi_power = run_command(f"networksetup -setairportpower {iface} on")
    if wifi_power.returncode != 0:
        print(f"Warning: Could not turn on WiFi: {wifi_power.stderr}")

    cam_ssid = f'CAM8Z8_{cam_mac.replace(":", "").upper()}'
    joined_cam_ssids.add(cam_ssid)

    print("Pause to enable Wi-Fi network activation...")
    time.sleep(10)

    for retry in range(4):
        print(f"Attempting to connect to {cam_ssid} (attempt {retry + 1}/4)...")
        cmd = f"networksetup -setairportnetwork {iface} {shlex.quote(cam_ssid)}"
        if password:
            cmd += f" {shlex.quote(password)}"
        connect_result = run_command(cmd)

        # networksetup returns 0 even on some failures and reports them on stdout
        output = (connect_result.stdout + connect_result.stderr).strip()
        if connect_result.returncode == 0 and not output:
            print(f"Joined {cam_ssid}, waiting for an IP address...")
            for _ in range(10):
                ip_check = run_command(f"ipconfig getifaddr {iface}")
                if ip_check.stdout.strip():
                    print(f"IP Address: {ip_check.stdout.strip()}")
                    break
                time.sleep(2)

            if run_command(ping_cmd("192.168.8.1")).returncode == 0:
                print("Camera is reachable!")
            else:
                print("Warning: camera not answering ping yet, carrying on")
            return True

        print(f"Connection attempt to {cam_ssid} failed: {output}")
        time.sleep(10)

    print("Failed to connect to camera WiFi")
    return False


def connect_to_cam_wifi(device, cam_mac, password=None):
    """Platform-agnostic function to connect to camera WiFi."""
    if is_macos():
        return connect_to_cam_wifi_macos(device, cam_mac, password)
    else:
        return connect_to_cam_wifi_linux(device, cam_mac, password)

        
CAM_HOST = "192.168.8.1"
CAM_PORT = 8080
base_url = f"http://{CAM_HOST}:{CAM_PORT}"

# (connect, read) seconds - without these a dropped WiFi link hangs forever
HTTP_TIMEOUT = (5, 30)
MAX_RECONNECTS = 3

progress_bytes = 0          # total bytes downloaded, to tell drops-with-progress from stuck
joined_cam_ssids = set()    # camera networks joined (macOS saves them - forgotten at the end)

def camera_reachable():
    """True if the camera's HTTP port answers, i.e. we're still on its WiFi."""
    try:
        with socket.create_connection((CAM_HOST, CAM_PORT), timeout=3):
            return True
    except OSError:
        return False


def cam_reset(session):
    reset_url = base_url + "/cmd/standby/reset"
    response = session.get(reset_url, timeout=HTTP_TIMEOUT)
    data = response.json()
    
def get_cam_id(session):
    info_url = base_url + "/cmd/getSetting"
    response = session.get(info_url, timeout=HTTP_TIMEOUT)
    data = response.json()
    print(data)
    return data["data"]["camera_name"]
        

# Source - https://stackoverflow.com/a/77873699
# Posted by AKX, modified by community. See post 'Timeline' for change history
# Retrieved 2026-05-12, License - CC BY-SA 4.0

import requests

def download_file(url : str, f : str, expected_size=None, attempts=5) -> bool:
    """Download url to f, resuming partial files.  Only returns True when the
    file is complete (matches the size the camera reported), because the caller
    deletes the file from the camera afterwards."""
    global progress_bytes
    for attempt in range(1, attempts + 1):
        have = os.path.getsize(f) if os.path.exists(f) else 0
        if expected_size and have == expected_size:
            print(f"Downloaded {f} ({have} bytes)")
            return True
        if expected_size and have > expected_size:
            os.remove(f)   # junk from some earlier attempt - start again
            have = 0
        if attempt > 1:
            print(f"Resuming {f} from {have} bytes (attempt {attempt}/{attempts})")

        if shutil.which("wget"):
            cmd = f"wget -c --timeout=30 --tries=1 -O {shlex.quote(f)} {shlex.quote(url)}"
        else:
            # macOS has curl but not wget.  -C - resumes; abort if under 1 KB/s
            # for 30s so a stalled or dropped WiFi link fails instead of hanging
            cmd = (f"curl -fS --connect-timeout 10 --speed-limit 1024 --speed-time 30 "
                   f"-C - -o {shlex.quote(f)} {shlex.quote(url)}")

        # not captured, so the progress bar / transfer speed is visible
        rc = subprocess.run(cmd, shell=True).returncode
        progress_bytes += max(0, (os.path.getsize(f) if os.path.exists(f) else 0) - have)

        if rc == 33:   # curl: server doesn't support resuming - start from scratch
            os.remove(f)
            continue
        if expected_size is None:
            if rc == 0:
                return True
        elif os.path.exists(f) and os.path.getsize(f) == expected_size:
            print(f"Downloaded {f} ({expected_size} bytes)")
            return True
        if not camera_reachable():
            break
    got = os.path.getsize(f) if os.path.exists(f) else 0
    print(f"Incomplete download of {f}: {got} of {expected_size or '?'} bytes - not deleting from camera")
    return False


def download_with_resume(sess: requests.Session, url: str, f):
    bytes_read = 0
    expected_length = None
    for attempt in range(10):
        if bytes_read:
            headers = {"Range": f"bytes={bytes_read}-"}
            expected_status = 206
        else:
            headers = {}
            expected_status = 200
        print(f"{url}: got {bytes_read} bytes...")
        resp = sess.get(url, stream=True, headers=headers, timeout=10)
        resp.raise_for_status()
        if resp.status_code != expected_status:
            raise ValueError(f"Unexpected status code: {resp.status_code}")

        try:
            for chunk in resp.iter_content(chunk_size=None):
                f.write(chunk)
                bytes_read += len(chunk)
        except requests.exceptions.ChunkedEncodingError:
            pass
        except requests.exceptions.ConnectionError:
            pass

    if len(data) != expected_length:
        raise ValueError(f"Expected {expected_length} bytes, got {len(data)}")




  
    
def process_images(session):
    url = base_url + "/list/detail/backward/900000/60"
    thumb_url = base_url + "/thumb/"
    file_url = base_url + "/file/"
    delete_url = base_url + "/cmd/delete/"

    try:
        cam_reset(session)
        camera = get_cam_id(session)

        # 1. Send the GET request
        print(f"Sending {url}")
        response = session.get(url, timeout=HTTP_TIMEOUT)
        
        # 2. Check if the request was successful (status code 200)
        # This raises an exception for 4XX or 5XX errors
        response.raise_for_status()

        # 3. Parse the JSON response into a Python dictionary or list
        data = response.json()

        images = data["data"]
        print(f"Received {url}; processing {len(images)} images")
        counter = 0
        for image in images:
            try:
                cam_reset(session)
                image_id = image["id"]
                image_date = image["date"]
                image_type = image["type"]
                filetype = "JPG" if image_type == 1 else "MP4"
                compressed_date = image_date.replace("-", "").replace(" ","").replace(":","")
                filename = f'{camera}_{compressed_date}_{image_id}.{filetype}'
                url = f'{file_url}{image_id}/{filetype}'
                print(url)
#                with open(filename, "wb") as f:
#                    download_with_resume(session, url, f)
                if download_file(url, filename, image.get("size")):
                  response = session.get(f'{delete_url}{image_id}/{filetype}', timeout = 30)
                  print(f'Received and deleted {filename}', flush=True)
                  counter += 1
                elif not camera_reachable():
                  print(f'Failed to download {filename} - camera no longer reachable')
                  return -1
                else:
                  print(f'Failed to download {filename} - will retry next pass')
            except ChunkedEncodingError as chunk_err: # can get 0 bytes read - carry on, we can try again..
                print(f"A chunked encoding error occurred - carrying on but a file was not deleted: try again")

        # Example: If the JSON has a key named 'items'
        # for item in data.get('items', []):
        #     print(item)
        print(f'Total {counter} images/movies saved')
        return counter
    except HTTPError as http_err:
        print(f"HTTP error occurred: {http_err}")
        return -1
    except Exception as err:
        print(f"An error occurred: {err}")
        print(traceback.print_exc())
        return -1

def drop_wifi_linux(ssid):
    """Disconnect from WiFi on Linux."""
    cmd = f"nmcli c down {ssid}"
    connect_result = run_command(cmd)

    if connect_result.returncode == 0:
        print(f"Successfully dropped connection to {ssid}!")
        return True
    else:
        print(f"Failed to disconnect: {connect_result.stderr.strip()}")
        return False

def macos_current_ssid(iface):
    """Name of the network we're on.  macOS redacts it for command line tools
    unless ipconfig's verbose mode is on (needs sudo), so flip that briefly."""
    run_command("sudo ipconfig setverbose 1")
    try:
        summary = run_command(f"ipconfig getsummary {iface}").stdout
    finally:
        run_command("sudo ipconfig setverbose 0")
    m = re.search(r'^\s+SSID : (.+)$', summary, re.MULTILINE)
    if m and m.group(1).strip() != "<redacted>":
        return m.group(1).strip()
    return None

def sudo_keepalive():
    """Ask for the Mac password once, and keep sudo's cached login fresh for the
    whole run (it otherwise expires after ~5 minutes and re-prompts later)."""
    print("Your Mac login password is needed to change WiFi settings (sudo).")
    if subprocess.run("sudo -v", shell=True).returncode != 0:
        return False
    def refresh():
        while True:
            time.sleep(60)
            if subprocess.run("sudo -n -v", shell=True, capture_output=True).returncode != 0:
                print("Note: sudo login expired - WiFi clean-up at the end may be skipped")
                return
    threading.Thread(target=refresh, daemon=True).start()
    return True

def keep_mac_awake():
    """Stop idle sleep while we run - sleeping drops WiFi, Bluetooth and sudo.
    (Closing the lid on battery will still sleep.)"""
    subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])

def drop_wifi_macos(ssids=None, devid=None):
    """Prepare macOS for the camera network; returns the network to go back to.

    Saved networks are left alone - if macOS hops back to one mid-download the
    download loop rejoins the camera and resumes.  AWDL (AirDrop/Continuity)
    is taken down as it hops the radio between channels and cripples throughput."""
    iface = macos_wifi_interface(devid)
    keep_mac_awake()
    if not sudo_keepalive():
        print("Warning: no sudo - can't detect your current WiFi or speed up transfers")
        return ssids[0] if ssids else None
    previous = macos_current_ssid(iface) or (ssids[0] if ssids else None)
    print(f"Current WiFi: {previous or 'unknown'} (will reconnect to it at the end)")
    run_command("sudo ifconfig awdl0 down")
    return previous

def drop_wifi(ssids, devid=None):
    """Platform-agnostic: leave the home WiFi.  Returns what restore_wifi needs."""
    if is_macos():
        return drop_wifi_macos(ssids, devid)
    else:
        for ssid in ssids or []:
            drop_wifi_linux(ssid)
        return ssids

def restore_wifi_linux(ssid, devid):
    """Reconnect to WiFi on Linux."""
    cmd = f"nmcli c up {ssid}"
    connect_result = run_command(cmd)

    if connect_result.returncode == 0:
        print(f"Successfully connected to {ssid}!")
        return True
    else:
        print(f"Failed to connect: {connect_result.stderr.strip()}")
        return False

def join_wifi_macos(iface, ssid, attempts=3):
    """Join a saved network (password comes from the keychain - never prompts,
    so unattended runs can't hang).  Retries, as joins often fail transiently."""
    for attempt in range(attempts):
        connect_result = run_command(f"networksetup -setairportnetwork {iface} {shlex.quote(ssid)}")
        output = (connect_result.stdout + connect_result.stderr).strip()

        if connect_result.returncode == 0 and not output:
            print(f"Successfully reconnected to {ssid}!")
            return True
        print(f"Failed to reconnect to {ssid}: {output}")
        time.sleep(5)
    return False

def restore_wifi_macos(previous, devid):
    """Forget the camera network(s), bring AWDL back and return to the network
    we started on.  If that isn't known (or won't join), cycle WiFi power so
    macOS auto-joins the best saved network itself."""
    iface = macos_wifi_interface(devid)
    for cam_ssid in joined_cam_ssids:
        run_command(f"sudo -n networksetup -removepreferredwirelessnetwork {iface} {shlex.quote(cam_ssid)}")
    if run_command("sudo -n ifconfig awdl0 up").returncode != 0:
        print("Could not re-enable AWDL (AirDrop) - it comes back on restart, or run: sudo ifconfig awdl0 up")

    if previous and join_wifi_macos(iface, previous):
        return True

    print("Restarting WiFi so macOS rejoins your usual network...")
    run_command(f"networksetup -setairportpower {iface} off")
    time.sleep(2)
    run_command(f"networksetup -setairportpower {iface} on")
    for _ in range(15):
        time.sleep(2)
        ip = run_command(f"ipconfig getifaddr {iface}").stdout.strip()
        if ip and not ip.startswith(CAM_HOST.rsplit(".", 1)[0] + "."):
            print(f"Back on your network (IP {ip})")
            return True
    print("WiFi didn't reconnect by itself - please pick a network from the WiFi menu")
    return False

def restore_wifi(saved, devid):
    """Platform-agnostic function to restore WiFi connection."""
    if is_macos():
        return restore_wifi_macos(saved, devid)
    elif saved:
        # NetworkManager keeps the profiles; bringing up the first is enough
        return restore_wifi_linux(saved[0], devid)


def main():
    # Initialize the parser
    parser = argparse.ArgumentParser(
        description="Network Interface Configuration Script",
        epilog="Example: python script.py -p mySecretPassword --ssid MyHomeWiFi"
    )

    # --- Mandatory Arguments ---
    # We use 'required=True' to ensure the user provides the password
    parser.add_argument(
        "-p", "--password", 
        required=True, 
        help="The camera WiFi password (Mandatory)"
    )

    # --- Optional Arguments ---
    parser.add_argument(
        "-b", "--bt-id", 
        help="Bluetooth interface ID (e.g., hci0)"
    )

    # --- Optional Arguments ---
    parser.add_argument(
        "-d", "--device-id", 
        help="Bluetooth device ID (e.g., mac of remote bluetooth, or name)"
    )
    
    parser.add_argument(
        "-w", "--wifi-id", 
        help="WiFi interface ID (e.g., wlan0; on macOS defaults to the Wi-Fi port, usually en0)"
    )
    
    parser.add_argument(
        "-s", "--ssid", action="append",
        help="Your home WiFi SSID/network name (Linux: brought down and back up; "
             "macOS: optional, only used if the current network can't be detected)"
    )

    # Parse the arguments
    args = parser.parse_args()
    if args.ssid:
        args.ssid = [x.strip() for s in args.ssid for x in s.split(",") if x.strip()]

    # Accessing the values
    print(f"--- Configuration Received ---")
    print(f"WiFi Password: {args.password}")
    print(f"Bluetooth ID:  {args.bt_id if args.bt_id else 'Not provided'}")
    print(f"WiFi ID:       {args.wifi_id if args.wifi_id else 'Not provided'}")
    print(f"WiFi SSID:     {', '.join(args.ssid) if args.ssid else 'Not provided'}")


    saved = drop_wifi(args.ssid, args.wifi_id)

    try:
        asyncio.run(run(args.bt_id, args.device_id, args.wifi_id, args.password))
    finally:
        # always put the previous network back, even on errors or Ctrl-C
        restore_wifi(saved, args.wifi_id)
        


if __name__ == "__main__":
    main()    
