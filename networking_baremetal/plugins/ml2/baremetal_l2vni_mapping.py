# Copyright (c) 2025 Rackspace Technology, Inc.
#
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from typing import cast

from neutron.common.ovn import constants as ovn_const
from neutron.common.ovn import utils as ovn_utils
from neutron.db import provisioning_blocks
from neutron.objects import ports
from neutron_lib.api.definitions import portbindings
from neutron_lib.callbacks import resources
from neutron_lib import exceptions as exc
from neutron_lib import constants as p_const
from neutron_lib.plugins import directory
from neutron_lib.plugins.ml2 import api
from oslo_config import cfg
from oslo_log import log as logging

LOG = logging.getLogger(__name__)

baremetal_l2vni_opts = [
    cfg.BoolOpt('create_localnet_ports',
                default=True,
                help='Automatically create OVN localnet ports to bridge '
                     'VXLAN overlay networks to physical networks for '
                     'baremetal. Disable if localnet ports are managed '
                     'externally or not needed.'),
]

cfg.CONF.register_opts(baremetal_l2vni_opts, group='baremetal_l2vni')

SUPPORTED_VNIC_TYPES = [portbindings.VNIC_BAREMETAL]

# NOTE(cardoe) This is where we want to use the TYPE from
# https://review.opendev.org/c/openstack/neutron-specs/+/952166
# NOTE(TheJulia): We should also likely include geneve as well,
# or make this configurable.
EVPN_TYPES = [p_const.TYPE_VXLAN]


class L2vniMechanismDriver(api.MechanismDriver):
    """ML2 mechanism driver for L2VNI binding

    This mechanism driver is called on port binding to facilitate the
    VTEP to VLAN binding necessary for EVPN networks to attach to
    baremetal ports, which may then connect to the environment through
    an EVPN connection, or through direct port attachments
    """

    @property
    def connectivity(self):
        return portbindings.CONNECTIVITY_L2

    def initialize(self):
        pass

    def _get_ovn_client(self):
        """Get OVN client from the OVN mechanism driver.

        :returns: OVN client instance or None if OVN driver not available
        """
        try:
            # Get the mechanism driver manager
            plugin = directory.get_plugin()
            if not hasattr(plugin, 'mechanism_manager'):
                LOG.warning("ML2 plugin does not have mechanism_manager")
                return None

            # Find the OVN mechanism driver
            for driver in plugin.mechanism_manager.ordered_mech_drivers:
                if hasattr(driver.obj, '_ovn_client'):
                    return driver.obj._ovn_client

            LOG.warning("OVN mechanism driver not found")
            return None
        except Exception as e:
            LOG.error("Failed to get OVN client: %s", e)
            return None

    def _get_local_chassis_name(self, ovn_client):
        """Get the local OVN chassis name.

        :param ovn_client: OVN client instance
        :returns: Chassis name string or None
        """
        try:
            # Try to get from OVN mech driver
            if hasattr(ovn_client, 'chassis'):
                return ovn_client.chassis

            # Try to get from config
            if hasattr(cfg.CONF, 'ovn') and hasattr(cfg.CONF.ovn,
                                                    'ovn_chassis_name'):
                return cfg.CONF.ovn.ovn_chassis_name

            # Fall back to hostname
            import socket
            hostname = socket.gethostname()
            LOG.debug("Using hostname as chassis name: %s", hostname)
            return hostname

        except Exception as e:
            LOG.error("Failed to determine local chassis name: %s", e)
            return None

    def _chassis_can_forward_physnet(self, ovn_client, physnet):
        """Check if local chassis can forward traffic for this physnet.

        A chassis can forward traffic for a physnet if it has the physnet
        configured in its ovn-bridge-mappings.

        :param ovn_client: OVN client instance
        :param physnet: Physical network name
        :returns: True if chassis has physnet, False otherwise
        """
        try:
            local_chassis = self._get_local_chassis_name(ovn_client)
            if not local_chassis:
                LOG.warning("Cannot determine local chassis, assuming "
                            "physnet %s is not available", physnet)
                return False

            # Get chassis from OVN Southbound
            if not hasattr(ovn_client, '_sb_idl'):
                LOG.debug("No southbound connection, assuming physnet "
                          "is configured")
                return True

            # Query chassis from Southbound database
            # Use lookup method to find chassis by name
            chassis = None
            for ch in ovn_client._sb_idl.tables['Chassis'].rows.values():
                if ch.name == local_chassis or ch.hostname == local_chassis:
                    chassis = ch
                    break

            if not chassis:
                LOG.warning("Local chassis %s not found in OVN, "
                            "cannot verify physnet availability",
                            local_chassis)
                return False

            # Check bridge mappings in external_ids
            bridge_mappings = chassis.external_ids.get(
                'ovn-bridge-mappings', '')

            # Format is "physnet1:br-provider,physnet2:br-ex"
            physnets = [mapping.split(':')[0].strip()
                        for mapping in bridge_mappings.split(',')
                        if ':' in mapping]

            has_physnet = physnet in physnets

            LOG.debug("Chassis %s bridge mappings: %s, has physnet %s: %s",
                      local_chassis, bridge_mappings, physnet, has_physnet)

            return has_physnet

        except Exception as e:
            LOG.error("Error checking chassis bridge mappings: %s. "
                      "Assuming physnet not available.", e)
            return False

    def _ensure_localnet_port(self,
                              context,
                              network_id,
                              physnet,
                              vlan_id: int):
        """Ensure a localnet port exists in OVN to bridge overlay to physnet.

        Creates a localnet port in OVN's logical switch that bridges the
        VXLAN overlay network to the physical network via the dynamic VLAN
        segment. This is idempotent - if the port already exists, it will
        not be recreated.

        :param context: PortContext instance
        :param network_id: Neutron network UUID
        :param physnet: Physical network name
        :param vlan_id: VLAN tag for the physical network
        """
        if not cfg.CONF.baremetal_l2vni.create_localnet_ports:
            LOG.debug("Localnet port creation disabled by config")
            return

        ovn_client = self._get_ovn_client()
        if not ovn_client:
            LOG.warning("Cannot create localnet port - OVN client unavailable")
            return

        # Check if this chassis can forward traffic for the physnet
        if not self._chassis_can_forward_physnet(ovn_client, physnet):
            LOG.debug("Chassis cannot forward physnet %s, skipping "
                      "localnet port creation", physnet)
            return

        try:
            # OVN logical switch name is crafted by helper function
            ls_name = ovn_utils.ovn_name(network_id)

            # Localnet port name includes physnet for uniqueness
            port_name = f"{ls_name}-localnet-{physnet}"

            # Check if localnet port already exists
            existing_port = ovn_client._nb_idl.lsp_get(port_name).execute(
                check_error=False)

            if existing_port:
                LOG.debug("Localnet port %s already exists for network %s "
                          "on physnet %s", port_name, network_id, physnet)
                return

            # Create the localnet port using atomic create_lswitch_port
            LOG.info("Creating localnet port %s for network %s to bridge "
                     "to physnet %s with VLAN %s", port_name, network_id,
                     physnet, vlan_id)

            # Build options for localnet port
            options = {
                "network_name": physnet,
                ovn_const.LSP_OPTIONS_LOCALNET_LEARN_FDB: 'true',
            }

            # Create localnet port atomically
            cmd = ovn_client._nb_idl.create_lswitch_port(
                lport_name=port_name,
                lswitch_name=ls_name,
                addresses=[ovn_const.UNKNOWN_ADDR],
                external_ids={},
                type=ovn_const.LSP_TYPE_LOCALNET,
                tag=vlan_id,
                options=options
            )

            # Execute the transaction
            ovn_client._transaction([cmd])

            LOG.info("Successfully created localnet port %s with VLAN tag %s",
                     port_name, vlan_id)

        except Exception as e:
            LOG.error("Failed to create localnet port for network %s "
                      "on physnet %s: %s", network_id, physnet, e)
            # Don't raise - this is an optimization, binding can still work

    def _remove_localnet_port(self, context, network_id, physnet):
        """Remove localnet port from OVN when dynamic segment is released.

        Cleans up the localnet port that bridges the VXLAN overlay to the
        physical network when the dynamic VLAN segment is no longer needed.

        :param context: PortContext instance
        :param network_id: Neutron network UUID
        :param physnet: Physical network name
        """
        if not cfg.CONF.baremetal_l2vni.create_localnet_ports:
            return

        ovn_client = self._get_ovn_client()
        if not ovn_client:
            LOG.debug("Cannot remove localnet port - OVN client unavailable")
            return

        try:
            # OVN logical switch name is crafted by helper function
            ls_name = ovn_utils.ovn_name(network_id)

            # Localnet port name includes physnet for uniqueness
            port_name = f"{ls_name}-localnet-{physnet}"

            # Check if localnet port exists
            existing_port = ovn_client._nb_idl.lsp_get(port_name).execute(
                check_error=False)

            if not existing_port:
                LOG.debug("Localnet port %s does not exist, nothing to "
                          "remove", port_name)
                return

            # Remove the localnet port
            LOG.info("Removing localnet port %s for network %s on physnet %s "
                     "as dynamic segment is being released",
                     port_name, network_id, physnet)

            ovn_client._nb_idl.lsp_del(port_name).execute(check_error=True)

            LOG.info("Successfully removed localnet port %s", port_name)

        except Exception as e:
            LOG.error("Failed to remove localnet port for network %s "
                      "on physnet %s: %s", network_id, physnet, e)
            # Don't raise - segment cleanup should continue

    def update_port_postcommit(self, context):
        vnic_type = context.current[portbindings.VNIC_TYPE]
        if vnic_type not in SUPPORTED_VNIC_TYPES:
            return

        vif_type = context.current[portbindings.VIF_TYPE]

        if vif_type == portbindings.VIF_TYPE_UNBOUND:
            # The lowest bound segment should be our dynamic segment
            segment = context.original_bottom_bound_segment
            if segment and segment[api.NETWORK_TYPE] == p_const.TYPE_VLAN:
                # If no host is bound to this segment now, release it
                if not ports.PortBindingLevel.get_objects(
                        context.plugin_context, segment_id=segment[api.ID]
                ):
                    # Clean up the localnet port before releasing the segment
                    physnet = segment.get(api.PHYSICAL_NETWORK)
                    if physnet:
                        self._remove_localnet_port(
                            context,
                            context.network.current['id'],
                            physnet
                        )
                    context.release_dynamic_segment(segment[api.ID])

        if vif_type == portbindings.VIF_TYPE_OTHER:
            # Complete OVN's L2 provisioning block for baremetal
            # This is really a workaround for odd OVN behavior which
            # could be a misconfiguration, we're not 100% sure yet.
            # Without it, the port never moves to ACTIVE, but realistically
            # the binding is still incomplete and the port doesn't entirely
            # work yet on the controller side because the created port is
            # declared shutdown which triggers the config reconcile which
            # creates this entry.
            provisioning_blocks.provisioning_complete(
                context._plugin_context, context.current['id'],
                resources.PORT, 'L2')

    def bind_port(self, context):
        if context.current[portbindings.VNIC_TYPE] not in SUPPORTED_VNIC_TYPES:
            return

        # This mechanism wants to trigger extra steps against networks
        # for which this plugin helps provide mappings and attachments for.
        for segment in context.network.network_segments:
            if segment[api.NETWORK_TYPE] in EVPN_TYPES:
                self._bind_port_segment(context, segment)
                # Fast out to avoid walking the rest of the list
                break

    def _bind_port_segment(self, context, bind_segment):
        """Dynamically allocates a VLAN segment to bind the segment to."""
        # This will only be set by
        # https://review.opendev.org/c/openstack/ironic/+/964570
        # TODO(TheJulia): See if we can have a default physnet setting,
        # just to make it a bit easier for operators who don't entirely
        # model physnets by default.
        physnet = context.current[portbindings.PROFILE].get(
            api.PHYSICAL_NETWORK, "")
        l2vni = context.top_bound_segment

        # TODO(TheJulia): Talk with cardoe, I think we've moved away from
        # this idea.
        # Maybe for
        # https://review.opendev.org/c/openstack/neutron-specs/+/952166
        # we can pass the physical_network as
        # EVPN_PHYSICAL_NET:VLAN_PHYSICAL_NET
        if bind_segment[api.NETWORK_TYPE] != p_const.TYPE_VXLAN:
            physnet = physnet.split(":")[-1]

        lower_segment = None
        for segment in context.network.network_segments:
            if (segment[api.NETWORK_TYPE] == p_const.TYPE_VLAN
                    and segment[api.PHYSICAL_NETWORK] == physnet):
                lower_segment = segment
                break
        if lower_segment:
            # NOTE(TheJulia): This may be overkill logging wise, but it makes
            # it pretty clear logging wise.
            LOG.debug("A lower segment (%s) is already existed in physical "
                      "network %s to attach to segmentation id %s.",
                      lower_segment.get(api.SEGMENTATION_ID),
                      physnet,
                      l2vni.get(api.SEGMENTATION_ID))
            if context.is_partial_segment(lower_segment):
                LOG.error("Lower segment in physical network %s is lacking "
                          "a segmentation id.", physnet)
                raise exc.InputError(
                    error_message="Lower segment is lacking segmentation id")
        else:
            # If we do not have a lower segment, we need to allocate it.
            lower_segment = context.allocate_dynamic_segment(
                {
                    api.PHYSICAL_NETWORK: physnet,
                    api.NETWORK_TYPE: p_const.TYPE_VLAN,
                }
            )
            LOG.debug("A lower_segment was not found to bind segmentation id "
                      "%s to physical network %s. Allocated: %s",
                      l2vni.get(api.SEGMENTATION_ID),
                      physnet,
                      lower_segment.get(api.SEGMENTATION_ID))

        # At this point through all the checks above, we know this is
        # always an integer
        vlan_id = cast(int, lower_segment.get(api.SEGMENTATION_ID))
        # Ensure OVN has a localnet port to bridge the overlay to the physnet
        self._ensure_localnet_port(
            context,
            context.network.current['id'],
            physnet,
            vlan_id
        )

        # record the current EVPN segment as bound and move on to binding
        # the VLAN segment
        context.continue_binding(bind_segment[api.ID], [lower_segment])
