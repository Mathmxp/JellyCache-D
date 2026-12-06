"""Render host-specific disk bindings. Read the host's mountinfo on stdin."""

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from core.config import DISK
from core.unraid_mounts import INVENTORY, array_mounts


def compose_override(disks):
    service = {
        "environment": {INVENTORY: ",".join(path.name for path in disks)},
        "volumes": [
            {"type": "bind", "source": str(path), "target": str(path),
             "read_only": False, "bind": {"create_host_path": False}}
            for path in disks
        ],
    }
    # JSON is a YAML subset accepted by Docker Compose.
    return json.dumps({"services": {"jellycache": service}}, indent=2)


def unraid_template(disks, source):
    root = ET.parse(source).getroot()
    if root.tag != "Container" or root.findtext("Name") != "jellycache-d":
        raise ValueError("Expected a jellycache-d Unraid container template")
    for node in root.findall("Config"):
        target = node.get("Target", "")
        path = Path(target)
        if node.get("Type") == "Path" and path.parent == Path("/mnt") and DISK.fullmatch(path.name):
            if (node.text or node.get("Default")) != target:
                raise ValueError(f"Existing mapping for {target} points to a different host path")
            root.remove(node)
        elif target == INVENTORY and node.get("Type") == "Variable":
            root.remove(node)
    for disk in disks:
        node = ET.SubElement(root, "Config", Name=f"Array disk {disk.name[4:]}", Target=str(disk),
                             Default=str(disk), Mode="rw", Type="Path", Display="always", Required="true")
        node.text = str(disk)
    names = ",".join(path.name for path in disks)
    node = ET.SubElement(root, "Config", Name="Detected array disks", Target=INVENTORY,
                         Default=names, Type="Variable", Display="advanced", Required="true")
    node.text = names
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("format", choices=["compose", "template"])
    parser.add_argument("--template", type=Path)
    args = parser.parse_args()
    disks = array_mounts(sys.stdin)
    if not disks:
        parser.exit(1, "No mounted Unraid array data disks found. Start the array and retry.\n")
    print("Detected " + ", ".join(map(str, disks)), file=sys.stderr)
    if args.format == "compose":
        print(compose_override(disks))
    elif args.template:
        print(unraid_template(disks, args.template))
    else:
        parser.error("template output needs an input --template")


if __name__ == "__main__":
    main()
