"""
BambuMQTTService: Manages the MQTT connection between the worker and individual printers.
"""

# MQTT connections.
import os
import ssl
import json
import time
import threading
import copy

import paho.mqtt.client as mqtt

# Worker cache (front end server can read)
from django.core.cache import cache

class BambuMQTTService:

    # Some printers only return all parameters if a "pushall" command is sent, and so this will be done periodically.
    PUSHALL_INTERVAL = 600 # 10 Minutes

    # Printers should be sending messages regularly, if messages aren't detected for this duration we can assume something is wrong.
    STALE_TIMEOUT = 30 # 30 Seconds

    # If a printer is disconnected for more than 60 seconds, send out a disconnected notification.
    DISCONNECT_NOTIFICATION_DELAY = 60 # seconds

    def __init__(self, machine, ip, port, token, serial, message_callback, connection_callback):

        self.machine = machine
        self.printerName = machine.name
        self.machinepk = machine.pk
        self.ip = ip
        self.port = port
        self.token = token
        self.serial = serial

        self.message_callback=lambda: message_callback()
        self.connection_callback=lambda connectionStatus: connection_callback(connectionStatus)
        
        self.last_message = None
        self.last_pushall = 0.0

        self.thread = None

        self.disconnected_at = None
        self.connection_pending = False
        self.client = mqtt.Client(clean_session=True)

        # TODO: Make this a parameter.
        self.client.username_pw_set("bblp", token)

        self.client.tls_set(cert_reqs=ssl.CERT_NONE, tls_version=ssl.PROTOCOL_TLSv1_2)
        self.client.tls_insecure_set(True)

        self.client.reconnect_delay_set(min_delay=1, max_delay=30)

        self.client.on_connect = self.on_connect
        self.client.on_subscribe = self.on_subscribe
        self.client.on_message = self.on_message
        self.client.on_disconnect = self.on_disconnect

    # Open a connection to the printer over MQTT
    def start(self):
        self._log("Starting MQTT Listener")

        self.thread = threading.Thread(
            target=self.run,
            daemon=True
        )

        self.thread.start()

    # MQTT connection and monitoring thread
    def run(self):

        next_pushall = time.monotonic() + self.PUSHALL_INTERVAL

        while True:
            try:

                if not self.client.is_connected() and not self.connection_pending:

                    result = self.client.connect(
                        self.ip,
                        self.port,
                        keepalive=60
                    )

                    self.connection_pending = True

                    self._log(f"MQTT Connection Requested: {result}")
                
                self.client.loop(timeout=1.0)

                now = time.monotonic()

                # Check if connection has been restored
                if self.client.is_connected():
                    self.disconnected_at = None
                elif (
                    self.disconnected_at is not None
                    and now - self.disconnected_at >= self.DISCONNECT_NOTIFICATION_DELAY
                ):
                    self.connection_callback(False)
                    self.disconnected_at = None

                # Detect if printer seems to have gone silent
                if self.client.is_connected() and self.last_message is not None and now - self.last_message > self.STALE_TIMEOUT:
                    self._log(f"Printer stale")
                    self.client.disconnect()

                # Send periodic PushAll messages
                if now >= next_pushall:
                    self.request_pushall()
                    next_pushall = now + self.PUSHALL_INTERVAL

            except Exception as exc:
                self.connection_pending = False
                self._log(f"MQTT loop error: {exc}")
                time.sleep(1)

    # Connect Event
    def on_connect(self, client, userdata, flags, rc):
        self.connection_pending = False

        if rc == 0:
            self._log("MQTT Connected Successfully")

            client.subscribe(f"device/{self.serial}/report")

            self.connection_callback(True)
        else:
            self._log(f"MQTT Connection Failed: {rc}")

    # Subscribe Event
    def on_subscribe(self, client, userdata, mid, granted_qos):
        self._log(f"MQTT Subscription active")

        self.request_pushall()

    # Disconnect Event
    def on_disconnect(self, client, userdata, rc):
        self.connection_pending = False
        self.last_message = None

        if rc != 0:
            self._log(f"Unexpected Disconnect (rc={rc})")
        else:
            self._log(f"Clean Disconnect")

        self.disconnected_at = time.monotonic()

    # Message Received Event
    def on_message(self, client, userdata, msg):
        if not msg.payload:
            return

        try:
            payload = json.loads(msg.payload.decode())
        except Exception as e:
            self._log(f"JSON error: {e}")
            return
        
        self.last_message = time.monotonic()

        # This printer's cache key
        cache_key = f"3dprinter:{self.machinepk}"

        # Get the existing data (from previous snapshots)
        existing = cache.get(cache_key, {})
        existing_payload = existing.get("payload", {})

        # Merge in the new data
        merged_payload = self.deep_merge(existing_payload, payload)

        # Update the cache with the new (merged) data
        cache.set(
            cache_key,
            {
                "payload": merged_payload,
                "last_seen": self.last_message,
            },
            timeout=3600
        )

        # Call the matching callback function
        if self.message_callback:
            try:
                self.message_callback()
            except Exception as e:
                self._log(f"Callback error: {e}")

    # Merge updated fields with existing fields (where all data hasn't been received).
    def deep_merge(self, old, new):

        if not isinstance(old, dict) or not isinstance(new, dict):
            return new

        merged = copy.deepcopy(old)

        for key, value in new.items():
            if (
                key in merged
                and isinstance(merged[key], dict)
                and isinstance(value, dict)
            ):
                merged[key] = self.deep_merge(merged[key], value)
            else:
                merged[key] = value

        return merged

    ## Printer Operations

    # Send a "pushall" command to the printer to get all field values.
    def request_pushall(self):

        if not self.client.is_connected():
            return

        now = time.monotonic()

        # Only send a pushall if required.
        if now - self.last_pushall < 10:
            return

        self._send_request_payload("pushing", "pushall")

        self.last_pushall = time.monotonic()

        self._log(f"Requested PushAll")

    # Stop the current print
    def request_stop_print(self):
        self._send_request_payload("print", "stop", {"param" : ""})

        self._log(f"Requested to Stop the Print")

    # Pause the current print
    def request_pause_print(self):
        self._send_request_payload("print", "pause", {"param" : ""})

        self._log(f"Requested to Pause the Print")

    # Resume the current print
    def request_resume_print(self):
        self._send_request_payload("print", "resume", {"param" : ""})

        self._log(f"Requested to Resume the Print")

    # Execute the specified raw gcode (on the printer's filesystem).
    def request_print_gcode(self, path: str):
        # Remove the leading slash from path
        relative = path.lstrip("/")

        self._send_request_payload("print", "gcode_file", {"param" : relative})

        self._log(f"Requested to Start GCode - " + relative)

    # Execute the specified print job (on the printer's filesystem).
    def request_print_project(self, path: str, plate: int = 1, use_ams: bool = True, timelapse: bool = False, bed_leveling: bool = True, flow_calibration: bool = True, vibration_calibration: bool = True, layer_inspection: bool = True):
        # Remove the leading slash from path
        relative = path.lstrip("/")
        
        self._send_request_payload("print", "project_file", {
            "param": f"Metadata/plate_{plate}.gcode",
            "url": f"ftp:///{relative}",
            "subtask_name": os.path.basename(relative),
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "bed_type": "auto",
            "use_ams": use_ams,
            "timelapse": timelapse,
            "bed_leveling": bed_leveling,
            "flow_cali": flow_calibration,
            "vibration_cali": vibration_calibration,
            "layer_inspect": layer_inspection
        })

        self._log(f"Requested to Start printing - " + relative)

    # Helpers

    # Sends a command to the printer.
    def _send_request_payload(self, commandCategory: str, commandName: str, customParameters: dict = {}):
        self._log(f"Sending Command - {commandCategory}.{commandName}")

        topic = f"device/{self.serial}/request"

        payload = {
            commandCategory: {
                # TODO: There's a chance that this needs to be incremented per-command, with the response using the corresponding ID.
                "sequence_id": "0",
                "command": commandName,
            }
        }

        payload[commandCategory] = self.deep_merge(payload[commandCategory], customParameters)

        result = self.client.publish(topic, json.dumps(payload))

        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            self._log(f"Command publish failed: {result.rc}")

    # Log a message about this MQTT Service
    def _log(self, message):
            print(f"[BambuMQTTService - {self.printerName}] - {message}")