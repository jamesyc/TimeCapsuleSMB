#include "plan.h"

/* The names heartbeats and titles use for roles and modes, apart from
 * topology.c so a test can link them without topology's ACP and address
 * helpers. */
const char *link_role_name(enum link_role role) {
    switch (role) {
    case LINK_ROLE_LAN: return "lan";
    case LINK_ROLE_WAN: return "wan";
    case LINK_ROLE_GUEST: return "guest";
    default: return "isolated";
    }
}

const char *router_mode_name(enum router_mode mode) {
    switch (mode) {
    case ROUTER_MODE_BRIDGE: return "bridge";
    case ROUTER_MODE_DHCP: return "dhcp";
    case ROUTER_MODE_NAT: return "nat";
    default: return "unknown";
    }
}
