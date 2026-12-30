"""Provision a powered-off SNO host for an external installer UI."""
import argparse
import json
import os
import re
import subprocess
from ipaddress import ip_network
from pathlib import Path
from urllib.parse import urlsplit

from assisted_service_client import models

import consts
import virsh_cleanup
from assisted_test_infra.test_infra import utils
from assisted_test_infra.test_infra.controllers.node_controllers.libvirt_controller import LibvirtController
from assisted_test_infra.test_infra.controllers.node_controllers.terraform_controller import TerraformController
from assisted_test_infra.test_infra.tools.assets import LibvirtNetworkAssets
from assisted_test_infra.test_infra.utils.entity_name import ClusterName
from assisted_test_infra.test_infra.utils.terraform_util import TerraformControllerUtil
from tests.config import ClusterConfig, TerraformConfig


def provision(name, directory, media):
    network = LibvirtNetworkAssets(assets_file=str(directory / "network.json")).get()
    subnet = ip_network(network.machine_cidr)
    address = str(subnet.network_address + 10)
    cluster = ClusterConfig(
        entity_name=ClusterName(prefix=name, suffix=name.rsplit("-", 1)[-1]),
        iso_download_path=str(media),
        platform=consts.Platforms.BARE_METAL,
    )
    config = TerraformConfig(
        net_asset=network,
        network_name=consts.TEST_NETWORK,
        tf_platform=consts.Platforms.BARE_METAL,
        masters_count=1,
        workers_count=0,
        arbiters_count=0,
        is_ipv4=True,
        is_ipv6=False,
        bootstrap_in_place=True,
        single_node_ip=address,
        api_vips=[models.ApiVip(ip=address)],
        ingress_vips=[models.IngressVip(ip=address)],
        master_memory=int(os.getenv("MASTER_MEMORY", "32768")),
        master_vcpu=int(os.getenv("MASTER_CPU", "4")),
        master_disk=int(os.getenv("MASTER_DISK", str(120 * 1024**3))),
        load_balancer_type=consts.LoadBalancerType.CLUSTER_MANAGED.value,
        storage_pool_path=str(Path("storage_pool").resolve()),
    )
    controller = TerraformController(config, cluster)
    controller.prepare_nodes()
    domain_name = f"{name}-master-0"
    with LibvirtController.connection_context() as connection:
        domain = connection.lookupByName(domain_name)
        if domain.isActive():
            raise RuntimeError("SNO domain is running before discovery media was supplied")
        manifest = {
            "domain_uuid": domain.UUIDString(),
            "address": address,
            "dns_server": str(subnet.network_address + 1),
            "base_domain": cluster.base_dns_domain,
        }
    (directory / "host.json").write_text(json.dumps(manifest))


def stage_iso(directory, media):
    url = (directory / "iso-url").read_text().strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Discovery media must use an HTTPS URL")
    temporary = media.with_suffix(".partial")
    try:
        utils.download_file(url, str(temporary), True)
        with temporary.open("rb") as image:
            image.seek(0x8001)
            if image.read(5) != b"CD001":
                raise ValueError("The discovery media is not an ISO")
        temporary.chmod(0o644)
        temporary.replace(media)
    finally:
        temporary.unlink(missing_ok=True)


def boot(directory, media):
    if media.stat().st_size == 0:
        raise ValueError("Discovery media has not been staged")
    manifest = json.loads((directory / "host.json").read_text())
    with LibvirtController.connection_context() as connection:
        domain = connection.lookupByUUIDString(manifest["domain_uuid"])
        if not domain.isActive():
            domain.create()


def resources_remain(connection, names):
    return any(
        resource.name() in names
        for list_resources in (connection.listAllDomains, connection.listAllNetworks, connection.listAllStoragePools)
        for resource in list_resources()
    )


def destroy(name, media):
    terraform_dir = Path(TerraformControllerUtil.get_folder(name)) / consts.Platforms.BARE_METAL
    state = terraform_dir / consts.TFSTATE_FILE
    if state.is_file():
        subprocess.run(
            ["make", "_destroy_terraform", f"CLUSTER_NAME={name}", f"PLATFORM={consts.Platforms.BARE_METAL}"],
            check=False,
        )
    suffix = name.rsplit("-", 1)[-1]
    names = {name, f"{name}-master-0", f"{consts.TEST_NETWORK}{suffix}", f"{consts.TEST_SECONDARY_NETWORK}{suffix}"}
    with LibvirtController.connection_context() as connection:
        if resources_remain(connection, names):
            # Provisioning can be interrupted before Terraform saves the resources.
            virsh_cleanup.clean_virsh_resources(
                skip_list=virsh_cleanup.DEFAULT_SKIP_LIST,
                resource_filter=[f"^{resource}$" for resource in sorted(names)],
            )
            if resources_remain(connection, names):
                raise RuntimeError("SNO libvirt resources remain after teardown")
    media.unlink(missing_ok=True)
    media.with_suffix(".partial").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "stage-iso", "boot", "destroy"))
    parser.add_argument("name")
    args = parser.parse_args()
    if not re.fullmatch(r"test-infra-sno-[0-9a-f]{12}", args.name):
        parser.error("Invalid SNO run name")

    directory = Path("build/sno") / args.name
    media = Path(consts.IMAGE_FOLDER) / f"{args.name}-discovery.iso"
    if args.action == "prepare":
        directory.mkdir(parents=True, exist_ok=True)
        media.parent.mkdir(parents=True, exist_ok=True)
        provision(args.name, directory, media)
    elif args.action == "stage-iso":
        stage_iso(directory, media)
    elif args.action == "boot":
        boot(directory, media)
    else:
        destroy(args.name, media)


if __name__ == "__main__":
    main()
