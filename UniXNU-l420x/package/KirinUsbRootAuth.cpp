// SPDX-License-Identifier: BSD-2-Clause-Patent
// Huawei Qingyun L420x (HiSilicon Kirin 9000C) macOS 27.3 (26C5035r) USB Root/Cryptex Authorizer,
// RamBlock Data Seed Launcher, and Built-in Kernel Switch Policy.
#include <IOKit/IOLib.h>
#include <IOKit/IOService.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IODeviceTreeSupport.h>
#include <IOKit/IOBSD.h>
#include <IOKit/storage/IOBlockStorageDevice.h>
#include <libkern/c++/OSData.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSIterator.h>
#include <libkern/c++/OSMetaClass.h>
#include <libkern/c++/OSNumber.h>
#include <libkern/c++/OSString.h>
#include <libkern/c++/OSSymbol.h>
#include <libkern/OSKextLib.h>
#include <libkern/crypto/sha2.h>
#include <pexpert/pexpert.h>
#include <mach/kmod.h>
#include <sys/param.h>

extern "C" {

extern kmod_info_t g_kernel_kmod_info;
void l420x_storage_base_init(void) __asm__("__GLOBAL__sub_I_IOBlockStorageDevice.cpp");
void l420x_storage_ram_init(void) __asm__("__GLOBAL__sub_I_NativeRamBlock.cpp");

// Built-in macOS 27.3 switches read by static_if_init() and PE_parse_boot_argn() without bloating
// DarwinBoot's 1000-byte command-line limit. Disables DEVELOPMENT scheduler/interrupt hygiene traps
// and enables scaled user timebase, lazy CS hashing, CPU GOP presentation, and VMM process filtering.
char PE_builtin_boot_args[] =
    "owner-staged-apps=1 owner-dataprotect=1 "
    "disable-jobs=com.apple.ReportMemoryException "
    "sched_preemption_disable_debug_mode=0 interrupt-masked-debug-mode=0 validation_disables=0x11040 "
    "timebase-user=1 cs-lazy=1 boot-payload-release=1 acm_fastsim=1 "
    "exec-env=iconservicesagent:CI_ENABLE_MPS=0 "
    "vmm-hide=adid,fairplayd,fairplaydeviceidentityd,akd,corebrightnessd,apsd,identityservicesd,imagent,"
    "AirPlayXPCHelper,AirPlayUIAgent,sharingd,rapportd,ControlCenter,wifip2pd,Weather,WeatherWidget "
    "disable-watchdogd=1 offline-legacy-cpu-present=1 gop-timed-present=1 kernel_stack_pages=2";

} // extern "C"

namespace {

// Pinned macOS 27.3 (26C5035r) APFS volume UUIDs from profiles/os/macos-27.3-26C5035r/profile.toml
static constexpr const char *kAllowedVolumeUUIDs[] = {
    "84581E99-85BE-4957-AC53-2947E887B3E4", // OS root volume
    "6678E466-2F88-4C56-9408-DC7361BAA0BA", // Cryptex1,SystemOS volume (dyld_shared_cache)
    "F2AEA010-C8EB-4AF8-92A9-4B90781CD668", // Cryptex1,AppOS volume (Safari / App cryptex)
};

static bool isPinnedVolumeUUID(const char *uuid) {
    if (!uuid || strlen(uuid) != 36) return false;
    for (const char *allowed : kAllowedVolumeUUIDs) {
        if (strcasecmp(uuid, allowed) == 0) return true;
    }
    return false;
}

static bool mediaBackedByKirinUsb(IOService *media) {
    unsigned depth = 0;
    for (IOService *cur = media; cur && depth < 64; cur = cur->getProvider(), ++depth) {
        const OSMetaClass *mc = cur->getMetaClass();
        const char *cls = mc ? mc->getClassName() : nullptr;
        if (cls && (strcmp(cls, "KirinXhci") == 0 ||
                    strcmp(cls, "KirinXhciNub") == 0 ||
                    strcmp(cls, "IOUSBMassStorageDriver") == 0)) {
            return true;
        }
    }
    return false;
}

static int queryVerifiedUsbVolume(dev_t device, const char *expectedUUID, uint8_t *manifestDigest) {
    OSDictionary *matching = IOService::serviceMatching("IOMedia");
    OSDictionary *properties = OSDictionary::withCapacity(2);
    OSNumber *mjr = OSNumber::withNumber(static_cast<unsigned>(major(static_cast<uint32_t>(device))), 32);
    OSNumber *mnr = OSNumber::withNumber(static_cast<unsigned>(minor(static_cast<uint32_t>(device))), 32);
    if (!matching || !properties || !mjr || !mnr) {
        OSSafeReleaseNULL(mnr);
        OSSafeReleaseNULL(mjr);
        OSSafeReleaseNULL(properties);
        OSSafeReleaseNULL(matching);
        return 0;
    }
    const bool ready = properties->setObject(kIOBSDMajorKey, mjr) &&
                       properties->setObject(kIOBSDMinorKey, mnr) &&
                       matching->setObject("IOPropertyMatch", properties);
    mnr->release();
    mjr->release();
    properties->release();
    OSIterator *iterator = ready ? IOService::getMatchingServices(matching) : nullptr;
    matching->release();
    if (!iterator) return 0;

    bool authorized = false;
    unsigned matches = 0;
    char matchedUUID[37] = {};
    while (OSObject *obj = iterator->getNextObject()) {
        IOService *media = OSDynamicCast(IOService, obj);
        if (!media) continue;
        if (++matches != 1) {
            authorized = false;
            break;
        }
        OSString *uuid = OSDynamicCast(OSString, media->getProperty("UUID"));
        const char *uuidStr = uuid ? uuid->getCStringNoCopy() : nullptr;
        if (!uuidStr || strlen(uuidStr) != 36) continue;
        if (expectedUUID && strcasecmp(expectedUUID, uuidStr) != 0) continue;
        if (!isPinnedVolumeUUID(uuidStr)) continue;
        if (!mediaBackedByKirinUsb(media)) continue;
        strlcpy(matchedUUID, uuidStr, sizeof(matchedUUID));
        authorized = true;
    }
    iterator->release();

    if (!authorized || matches != 1) {
        if (manifestDigest) bzero(manifestDigest, SHA384_DIGEST_LENGTH);
        return 0;
    }
    if (manifestDigest) {
        static const char kDomain[] = "UniXNU.L420x.USBVerifiedVolume.26C5035r.v1";
        SHA384_CTX ctx;
        SHA384_Init(&ctx);
        SHA384_Update(&ctx, kDomain, sizeof(kDomain));
        SHA384_Update(&ctx, matchedUUID, 36);
        SHA384_Final(manifestDigest, &ctx);
    }
    return 1;
}

static const OSMetaClass *gStorageParent = nullptr;
static bool gRamdiskStarted = false;

} // namespace

extern "C" int native_verified_block_root_authorized(dev_t device) {
    return queryVerifiedUsbVolume(device, nullptr, nullptr);
}

extern "C" int native_verified_block_manifest_sha384(dev_t device, const char *uuid, uint8_t digest[48]) {
    if (!digest) return 0;
    bzero(digest, SHA384_DIGEST_LENGTH);
    if (!uuid || strlen(uuid) != 36) return 0;
    return queryVerifiedUsbVolume(device, uuid, digest);
}

extern "C" int native_verified_block_volume_device(const char *uuid, dev_t *device, char *path, size_t size) {
    if (!uuid || !device || !path || size < 6 || strlen(uuid) != 36) return 0;
    *device = NODEV;
    path[0] = 0;

    // Wait up to 20s (200 * 100ms) so sibling APFS containers on the USB 3.0 drive
    // (SystemOS 6678E466... and App F2AEA010...) finish asynchronous APFS container probing
    // even if OS (84581E99...) matched a few milliseconds earlier.
    for (unsigned attempt = 0; attempt < 200u; ++attempt) {
        OSDictionary *matching = IOService::serviceMatching("IOMedia");
        OSDictionary *properties = OSDictionary::withCapacity(1);
        OSString *wanted = OSString::withCString(uuid);
        if (!matching || !properties || !wanted) {
            OSSafeReleaseNULL(wanted);
            OSSafeReleaseNULL(properties);
            OSSafeReleaseNULL(matching);
            return 0;
        }
        const bool ready = properties->setObject("UUID", wanted) &&
                           matching->setObject("IOPropertyMatch", properties);
        wanted->release();
        properties->release();
        OSIterator *iterator = ready ? IOService::getMatchingServices(matching) : nullptr;
        matching->release();

        unsigned matches = 0;
        bool found = false;
        dev_t candidate = NODEV;
        char candidatePath[64] = {};
        if (iterator) {
            while (OSObject *obj = iterator->getNextObject()) {
                IOService *media = OSDynamicCast(IOService, obj);
                if (!media) continue;
                if (++matches != 1) {
                    found = false;
                    break;
                }
                OSString *identity = OSDynamicCast(OSString, media->getProperty("UUID"));
                OSString *name = OSDynamicCast(OSString, media->getProperty(kIOBSDNameKey));
                OSNumber *mjr = OSDynamicCast(OSNumber, media->getProperty(kIOBSDMajorKey));
                OSNumber *mnr = OSDynamicCast(OSNumber, media->getProperty(kIOBSDMinorKey));
                if (!identity || strcasecmp(identity->getCStringNoCopy(), uuid) != 0 ||
                    !name || !mjr || !mnr || !name->getLength() ||
                    name->getLength() >= sizeof(candidatePath) - 6 || name->getLength() >= size - 6 ||
                    mjr->unsigned64BitValue() > 255 || mnr->unsigned64BitValue() > 0xffffff) {
                    continue;
                }
                candidate = static_cast<dev_t>(makedev(mjr->unsigned32BitValue(), mnr->unsigned32BitValue()));
                if (!native_verified_block_root_authorized(candidate)) continue;
                snprintf(candidatePath, sizeof(candidatePath), "/dev/%s", name->getCStringNoCopy());
                found = true;
            }
            iterator->release();
        }
        if (found && matches == 1) {
            *device = candidate;
            strlcpy(path, candidatePath, size);
            IOLog("l420x-root: authorized volume %s -> %s (dev=0x%x)\n", uuid, candidatePath, (unsigned)candidate);
            return 1;
        }
        IOSleep(100);
    }
    IOLog("l420x-root: TIMED OUT waiting for volume %s\n", uuid);
    return 0;
}

extern "C" const OSMetaClass *native_source_storage_parent(void) {
    if (!gStorageParent) panic("l420x-storage: metaclass initialized before IOStorageFamily");
    return gStorageParent;
}

// Strong zero fallbacks for NativeRamBlock's optional persistent store hooks (volatile 2 GiB sparse RAM seed)
extern "C" unsigned native_ufs_store_mode(void) { return 0; }
extern "C" int native_ufs_store_open(uint64_t, uint64_t *, const char **) { return -1; }
extern "C" int native_ufs_store_read(uint64_t, uint32_t, void *) { return -1; }
struct NativeUfsStoreRun { uint64_t rel; uint32_t blocks; void *dst; };
extern "C" int native_ufs_store_readv(const NativeUfsStoreRun *, uint32_t) { return -1; }
extern "C" int native_ufs_store_write(uint64_t, uint32_t, const void *) { return -1; }
extern "C" int native_ufs_store_write_cached(uint64_t, uint32_t, const void *) { return -1; }
extern "C" int native_ufs_store_sync(void) { return -1; }
extern "C" unsigned native_ufs_store_gpt_check(void) { return 0xff; }

extern "C" void l420x_ramdisk_probe(void) {
    if (gRamdiskStarted) return;
    gRamdiskStarted = true;

    IORegistryEntry *map = IORegistryEntry::fromPath("/chosen/memory-map", gIODTPlane);
    const bool hasSeed = map && (map->getProperty("PackedRAMDisk") || map->getProperty("RAMDisk"));
    const bool hasAddon = map && (map->getProperty("GpuAddon") != nullptr);
    OSSafeReleaseNULL(map);
    if (!hasSeed && !hasAddon) {
        IOLog("l420x-ramdisk: no PackedRAMDisk/RAMDisk in /chosen/memory-map, skipping\n");
        return;
    }

    OSReturn status = OSKextLoadKextWithIdentifier("com.apple.iokit.IOStorageFamily");
    if (status != kOSReturnSuccess && status != kOSKextReturnStartStopError) {
        IOLog("l420x-ramdisk: IOStorageFamily load failed (0x%x)\n", (unsigned)status);
        return;
    }
    const OSSymbol *sym = OSSymbol::withCString("IOBlockStorageDevice");
    gStorageParent = sym ? OSMetaClass::getMetaClassWithName(sym) : nullptr;
    OSSafeReleaseNULL(sym);
    if (!gStorageParent || gStorageParent->getClassSize() != sizeof(IOBlockStorageDevice)) {
        panic("l420x-ramdisk: IOBlockStorageDevice size mismatch (%u vs %lu)",
              gStorageParent ? gStorageParent->getClassSize() : 0, sizeof(IOBlockStorageDevice));
    }

    status = OSKextLoadKextWithIdentifier("com.apple.filesystems.apfs");
    if (status != kOSReturnSuccess && status != kOSKextReturnStartStopError) {
        IOLog("l420x-ramdisk: APFS load failed (0x%x)\n", (unsigned)status);
        return;
    }

    void *handle = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
    if (!handle) panic("l420x-ramdisk: preModLoad failed");
    l420x_storage_base_init();
    l420x_storage_ram_init();
    status = OSMetaClass::postModLoad(handle);
    if (status != kOSReturnSuccess) {
        panic("l420x-ramdisk: postModLoad failed (0x%x)", (unsigned)status);
    }

    if (!hasSeed) return;

    OSDictionary *matching = IOService::serviceMatching("IOPlatformExpertDevice");
    IOService *provider = matching ? IOService::waitForMatchingService(matching, 5000000000ULL) : nullptr;
    OSSafeReleaseNULL(matching);
    if (!provider) {
        IOLog("l420x-ramdisk: IOPlatformExpertDevice unavailable\n");
        return;
    }

    IOService *disk = OSDynamicCast(IOService, OSMetaClass::allocClassWithName("NativeRamBlock"));
    if (!disk || !disk->init() || !disk->attach(provider) || !disk->start(provider)) {
        panic("l420x-ramdisk: NativeRamBlock start failed");
    }
    OSSafeReleaseNULL(provider);
    IOLog("l420x-ramdisk: NativeRamBlock Data seed disk started!\n");
}
