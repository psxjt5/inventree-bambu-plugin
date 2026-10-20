# dialogs/printfile.py
from rest_framework import generics, serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from ..bambuftpsservice import BambuFTPSService
from ..bambuutils import BambuUtils, PrinterNotFound


class PrintFileSerializer(serializers.Serializer):
    path = serializers.CharField(label="File")

    def validate_path(self, value):
        if not value.lower().endswith(BambuFTPSService.PRINTABLE_EXTENSIONS):
            raise serializers.ValidationError("Choose a .gcode.3mf or .gcode file")
        return value


class PrintFileDialog(generics.GenericAPIView):
    """Start printing a file that's already on the printer."""

    permission_classes = [IsAuthenticated]
    serializer_class = PrintFileSerializer

    def post(self, request, pk):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        """Pauses the current print."""
        try:
            mqtt = BambuUtils.get_printer_mqtt_service(pk)
        except PrinterNotFound:
            return Response({"error": "Printer not found"}, status=404)
        except PrinterMQTTServiceNotFound:
            return Response({"error": "Printer MQTT Service not available"}, status=503)
        
        mqtt.request_print_project(serializer.validated_data["path"])
        
        return Response(status=202)