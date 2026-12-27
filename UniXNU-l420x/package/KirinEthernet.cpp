// SPDX-License-Identifier: BSD-2-Clause-Patent
// Huawei Qingyun L420x (HiSilicon Kirin 9000C) virtual en0 IOEthernetController for macOS 27.3.
// IOTimeSyncFamily derives the TimeSync clock ID from the MAC of an IOEthernetInterface;
// without en0, clocksyncd gets no clock and WindowServer (QuartzCore) waits on clocksyncd.
#include <IOKit/IOLib.h>
#include <libkern/c++/OSMetaClass.h>
#include <libkern/OSKextLib.h>
#include <pexpert/pexpert.h>
#include <IOKit/IODeviceTreeSupport.h>
#include <kern/thread.h>
#include <sys/errno.h>
#include <sys/systm.h>
#include <net/kpi_interface.h>
#include <IOKit/IOUserClient.h>

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-anon-enum-enum-conversion"
#define __PRIVATE_SPI__
#include <IOKit/network/IOEthernetController.h>
#include <IOKit/network/IOEthernetInterface.h>
#include <IOKit/network/IONetworkMedium.h>
#include <IOKit/network/IOOutputQueue.h>
#pragma clang diagnostic pop

static_assert(sizeof(IOEthernetController) == KIRIN_ETHERNET_CONTROLLER_SIZE, "IOEthernetController size matches collection");
static_assert(sizeof(IOEthernetInterface) == KIRIN_ETHERNET_INTERFACE_SIZE, "IOEthernetInterface size matches collection");

extern "C" kmod_info_t g_kernel_kmod_info;
extern "C" void kirin_ethernet_static_init(void) __asm__("__GLOBAL__sub_I_KirinEthernet.cpp");

#define KIRIN_SIOCSA80211 0x802869c8UL
#define KIRIN_SIOCGA80211 0xc02869c9UL

namespace {

static bool makeBoardMac(uint8_t m[6]) {
    IORegistryEntry *chosen = IORegistryEntry::fromPath("/chosen", gIODTPlane);
    OSData *id = chosen ? OSDynamicCast(OSData, chosen->getProperty("unique-chip-id")) : nullptr;
    uint64_t seed = 0x4c343230784d4143ULL;
    if (id && id->getLength() >= sizeof(seed)) {
        uint64_t dtSeed = 0;
        memcpy(&dtSeed, id->getBytesNoCopy(), sizeof(dtSeed));
        if (dtSeed) seed = dtSeed;
    }
    OSSafeReleaseNULL(chosen);
    uint64_t h = 0xcbf29ce484222325ull;
    for (unsigned i = 0; i < 8; ++i) h = (h ^ ((seed >> (8 * i)) & 0xff)) * 0x100000001b3ull;
    for (unsigned i = 0; i < 6; ++i) m[i] = static_cast<uint8_t>(h >> (8 * i));
    m[0] = static_cast<uint8_t>((m[0] & 0xfe) | 0x02);
    return true;
}

} // namespace

class KirinWifiInterface : public IOEthernetInterface {
    OSDeclareDefaultStructors(KirinWifiInterface)
public:
    const char *getNamePrefix() const override { return "en"; }

    SInt32 performCommand(IONetworkController *controller, unsigned long cmd, void *arg0, void *arg1) override {
        if (cmd == KIRIN_SIOCSA80211 || cmd == KIRIN_SIOCGA80211) {
            return ENXIO;
        }
        return IOEthernetInterface::performCommand(controller, cmd, arg0, arg1);
    }

    IOReturn newUserClient(task_t owningTask, void *securityID, UInt32 type, IOUserClient **handler) override {
        if (type != 0) return IOEthernetInterface::newUserClient(owningTask, securityID, type, handler);
        return kIOReturnNotReady;
    }

    IOReturn attachToDataLinkLayer(IOOptionBits options, void *parameter) override {
        setInterfaceSubType(IFNET_SUBFAMILY_WIFI);
        const IOReturn result = IOEthernetInterface::attachToDataLinkLayer(options, parameter);
        if (result == kIOReturnSuccess) {
            char name[16];
            snprintf(name, sizeof(name), "%s%u", getNamePrefix(), getUnitNumber());
            setProperty("IOInterfaceName", name);
        }
        return result;
    }
};

OSDefineMetaClassAndStructors(KirinWifiInterface, IOEthernetInterface)

class KirinEthernet : public IOEthernetController {
    OSDeclareDefaultStructors(KirinEthernet)
    IOEthernetInterface *interface = nullptr;
    const IONetworkMedium *medium = nullptr;
    uint8_t address[6] = {};
public:
    UInt32 getFeatures() const override { return kIONetworkFeatureNoBSDWait; }

    IONetworkInterface *createInterface() override {
        KirinWifiInterface *made = OSTypeAlloc(KirinWifiInterface);
        if (made && !made->init(this)) OSSafeReleaseNULL(made);
        return made;
    }

    IOReturn getHardwareAddress(IOEthernetAddress *out) override {
        if (!out) return kIOReturnBadArgument;
        memcpy(out->bytes, address, sizeof(address));
        return kIOReturnSuccess;
    }

    IOReturn enable(IONetworkInterface *) override {
        setLinkStatus(kIONetworkLinkValid | kIONetworkLinkActive, medium, 1000ULL * 1000 * 1000);
        return kIOReturnSuccess;
    }

    IOReturn disable(IONetworkInterface *) override {
        setLinkStatus(kIONetworkLinkValid, nullptr);
        return kIOReturnSuccess;
    }

    UInt32 outputPacket(mbuf_t packet, void *) override {
        freePacket(packet);
        return ENOBUFS;
    }

    IOReturn setPromiscuousMode(bool) override { return kIOReturnSuccess; }
    IOReturn setMulticastMode(bool) override { return kIOReturnSuccess; }
    IOReturn setMulticastList(IOEthernetAddress *, UInt32) override { return kIOReturnSuccess; }

    bool start(IOService *provider) override {
        if (!makeBoardMac(address) || !IOEthernetController::start(provider)) return false;
        OSDictionary *media = OSDictionary::withCapacity(1);
        IONetworkMedium *auto1g = IONetworkMedium::medium(IOMediumType(kIOMediumIEEE80211Auto), 1000ULL * 1000 * 1000);
        const bool ok = media && auto1g && IONetworkMedium::addMedium(media, auto1g) && publishMediumDictionary(media);
        medium = ok ? IONetworkMedium::getMediumWithType(getMediumDictionary(), auto1g->getType()) : nullptr;
        OSSafeReleaseNULL(auto1g);
        OSSafeReleaseNULL(media);
        if (!ok || !medium || !setSelectedMedium(medium)) return false;
        setProperty("IOBuiltin", true);
        setProperty("IOClassNameOverride", "IO80211Controller");
        if (!attachInterface(reinterpret_cast<IONetworkInterface **>(&interface), false)) return false;
        interface->setProperty("IO80211InterfaceRole", "Infrastructure");
        interface->setProperty("NativeSandboxGrantProcess", "airportd,sharingd,wifivelocityd,wifip2pd,rapportd");
        interface->registerService();
        IOLog("l420x-eth: virtual en0 published (%02x:%02x:%02x:%02x:%02x:%02x)\n",
              address[0], address[1], address[2], address[3], address[4], address[5]);
        return true;
    }

    void stop(IOService *provider) override {
        if (interface) {
            detachInterface(interface);
            OSSafeReleaseNULL(interface);
        }
        IOEthernetController::stop(provider);
    }
};

OSDefineMetaClassAndStructors(KirinEthernet, IOEthernetController)

namespace {

static void ethernetWorker(void *, wait_result_t) {
    const OSReturn loaded = OSKextLoadKextWithIdentifier("com.apple.iokit.IONetworkingFamily");
    if (loaded != kOSReturnSuccess && loaded != kOSKextReturnStartStopError) {
        IOLog("l420x-eth: IONetworkingFamily load failed (0x%x)\n", (unsigned)loaded);
        thread_terminate(current_thread());
    }
    void *handle = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
    if (!handle) thread_terminate(current_thread());
    kirin_ethernet_static_init();
    if (OSMetaClass::postModLoad(handle) != kOSReturnSuccess) {
        IOLog("l420x-eth: postModLoad failed\n");
        thread_terminate(current_thread());
    }
    KirinEthernet *ctrl = OSTypeAlloc(KirinEthernet);
    IOService *parent = IOService::getResourceService();
    bool attached = false;
    if (ctrl && parent && ctrl->init(nullptr) && (attached = ctrl->attach(parent)) && ctrl->start(parent)) {
        ctrl->registerService();
        ctrl->retain();
    } else {
        if (attached) ctrl->detach(parent);
        IOLog("l420x-eth: KirinEthernet start failed\n");
    }
    OSSafeReleaseNULL(ctrl);
    thread_terminate(current_thread());
}

} // namespace

extern "C" void l420x_ethernet_probe(void) {
    unsigned enabled = 0;
    if (!PE_parse_boot_argn("ethernet", &enabled, sizeof(enabled)) || enabled != 1) return;
    thread_t thread = nullptr;
    if (kernel_thread_start(ethernetWorker, nullptr, &thread) == KERN_SUCCESS) {
        thread_deallocate(thread);
    }
}
