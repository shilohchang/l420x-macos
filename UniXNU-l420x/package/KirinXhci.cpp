// SPDX-License-Identifier: BSD-2-Clause-Patent
// Huawei Qingyun L420x (HiSilicon Kirin 9000C) Synopsys DWC3 MMIO xHCI host bridge
// for Apple's native AppleUSBXHCI / IOUSBHostFamily / IOUSBMassStorageDriver / IOUSBHostHIDDevice stack.
//
// Hardware facts (verified from L420x /proc/iomem, /proc/interrupts, and ACPI DSDT PNP0D10):
//   - xHCI MMIO base: 0xEFC00000 (0x8000 bytes xHCI register window; UEFI leaves controller & PHY powered in Host mode)
//   - GICv3 SPI:      INTID 172 (SPI 140, Level ActiveHigh)
//   - DMA:            non-coherent (_CCA = 0)
#include "OriginalUsbXhciABI.h"
#include <IOKit/IOLib.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IOWorkLoop.h>
#include <IOKit/IOTimerEventSource.h>
#include <IOKit/IOFilterInterruptEventSource.h>
#include <IOKit/pwr_mgt/IOPM.h>
#include <kern/thread.h>
#include <kern/clock.h>
#include <pexpert/pexpert.h>

extern "C" {
int armcpu_spi_attach(uint32_t intid, bool edge, void (*fn)(void *), void *arg, uint32_t *count, uint64_t *last);
int armcpu_spi_mask(uint32_t intid, bool masked);
}

namespace {

constexpr uint64_t kXhciBase = 0xEFC00000ULL;
constexpr uint64_t kXhciSize = 0x8000ULL;
constexpr uint32_t kXhciIrq  = 172u; // GICv3 INTID 172 (SPI 140, Level ActiveHigh)

static inline void mmioBarrier() {
    __asm__ volatile("dsb sy" ::: "memory");
}

static inline uint64_t readReg64LoHi(const volatile uint32_t *reg) {
    const uint64_t lo = reg[0];
    const uint64_t hi = reg[1];
    return lo | (hi << 32);
}

struct MmioMap {
    IOMemoryMap *map = nullptr;
    volatile uint32_t *va = nullptr;
};

static MmioMap gXhciRegs;
static volatile uint32_t gIrqCount = 0;

static bool mapXhciRegs() {
    if (gXhciRegs.va) return true;
    IODeviceMemory *mem = IODeviceMemory::withRange(kXhciBase, kXhciSize);
    if (!mem) return false;
    IOMemoryMap *map = mem->map(kIOMapInhibitCache);
    mem->release();
    if (!map) return false;
    gXhciRegs.map = map;
    gXhciRegs.va = reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress());
    return gXhciRegs.va != nullptr;
}

} // namespace

class KirinXhciNub;
static KirinXhciNub *volatile gActiveNub = nullptr;
static bool gLineAttached = false;

class KirinXhciNub : public IOService {
    OSDeclareDefaultStructors(KirinXhciNub)
    IOInterruptAction action = nullptr;
    OSObject *target = nullptr;
    void *refcon = nullptr;
    bool enabled = false;

    static void primaryIrq(void *) {
        KirinXhciNub *self = gActiveNub;
        __atomic_fetch_add(&gIrqCount, 1u, __ATOMIC_RELAXED);
        if (self && self->action) {
            self->action(self->target, self->refcon, self, 0);
        }
    }

    void syncMask() {
        if (gActiveNub == this) {
            armcpu_spi_mask(kXhciIrq, !enabled);
        }
    }

public:
    IOReturn getInterruptType(int source, int *type) override {
        if (source != 0 || !type) return kIOReturnNoInterrupt;
        *type = kIOInterruptTypeLevel;
        return kIOReturnSuccess;
    }

    IOReturn registerInterrupt(int source, OSObject *owner, IOInterruptAction handler, void *context) override {
        if (source != 0 || !handler) return kIOReturnNoInterrupt;
        if (action) return kIOReturnNoResources;
        target = owner;
        refcon = context;
        action = handler;
        enabled = false;
        __asm__ volatile("dmb ish" ::: "memory");
        gActiveNub = this;
        if (!gLineAttached) {
            if (armcpu_spi_attach(kXhciIrq, false, primaryIrq, nullptr, nullptr, nullptr) != kIOReturnSuccess) {
                action = nullptr;
                return kIOReturnNoResources;
            }
            gLineAttached = true;
        }
        syncMask();
        return kIOReturnSuccess;
    }

    IOReturn unregisterInterrupt(int source) override {
        if (source != 0) return kIOReturnNoInterrupt;
        enabled = false;
        syncMask();
        action = nullptr;
        target = nullptr;
        refcon = nullptr;
        return kIOReturnSuccess;
    }

    IOReturn enableInterrupt(int source) override {
        if (source != 0) return kIOReturnNoInterrupt;
        enabled = true;
        syncMask();
        return kIOReturnSuccess;
    }

    IOReturn disableInterrupt(int source) override {
        if (source != 0) return kIOReturnNoInterrupt;
        enabled = false;
        syncMask();
        return kIOReturnSuccess;
    }
};

OSDefineMetaClassAndStructors(KirinXhciNub, IOService)

class KirinXhci : public AppleUSBXHCI {
    OSDeclareDefaultStructors(KirinXhci)
#if defined(KIRIN_XHCI_HAS_INTR_HOOKS)
    IOTimerEventSource *secondaryTimer = nullptr;
    IOFilterInterruptEventSource *secondaryIsoSource = nullptr;
    uint64_t lastActivityAbs = 0;
    uint64_t idleWindowAbs = 0;
    volatile uint32_t secAttached = 0;
    volatile uint64_t lastDbAbs = 0;

    static bool secondaryIsoFilter(OSObject *, IOFilterInterruptEventSource *) {
        return false;
    }

    static void secondaryIsoAction(OSObject *owner, IOInterruptEventSource *source, int count) {
        auto *host = static_cast<KirinXhci *>(owner);
        if (!host || host->isInactive() || !gXhciRegs.va || host->getPowerState() != 3) return;
        host->AppleUSBXHCI::isochronousInterrupt(source, count);
    }

    static void secondaryTimerAction(OSObject *owner, IOTimerEventSource *timer) {
        auto *host = static_cast<KirinXhci *>(owner);
        if (!host || host->isInactive() || !__atomic_load_n(&host->secAttached, __ATOMIC_ACQUIRE)) return;
        bool progress = false;
        if (gXhciRegs.va && host->getPowerState() == 3) {
            progress = host->serviceSecondaryInterrupts();
        }
        if (!host->isInactive() && __atomic_load_n(&host->secAttached, __ATOMIC_ACQUIRE) && timer) {
            const uint64_t now = mach_absolute_time();
            if (progress) host->lastActivityAbs = now;
            const uint64_t dbAbs = __atomic_load_n(&host->lastDbAbs, __ATOMIC_ACQUIRE);
            const uint64_t latest = dbAbs > host->lastActivityAbs ? dbAbs : host->lastActivityAbs;
            const bool fast = latest != 0ull && now >= latest && (now - latest) < host->idleWindowAbs;
            if (fast) timer->setTimeoutUS(200);
            else timer->setTimeoutMS(4);
        }
    }

    bool serviceSecondaryInterrupts() {
        const volatile uint32_t *regs = gXhciRegs.va;
        if (!regs) return false;
        const uint32_t runtimeOffset = regs[0x18 / 4] & ~31u;
        const uint32_t count = (regs[1] >> 8) & 0x7ffu;
        if (runtimeOffset < 0x20 || runtimeOffset > 0x8000 - 0x80 || count < 2) return false;
        const volatile uint32_t *normal = regs + (runtimeOffset + 0x40) / 4;
        const volatile uint32_t *iso    = regs + (runtimeOffset + 0x60) / 4;
        const bool normalReady = (normal[2] & 0xffffu) != 0;
        const bool isoReady    = count > 2 && (iso[2] & 0xffffu) != 0;
        const uint64_t normalBefore = normalReady ? readReg64LoHi(normal + 6) : 0;
        const uint64_t isoBefore    = isoReady ? readReg64LoHi(iso + 6) : 0;

        if (isoReady && secondaryIsoSource) {
            secondaryIsoAction(this, secondaryIsoSource, 0);
        }
        if (normalReady) {
            uint64_t passBefore = normalBefore;
            for (uint32_t pass = 0; pass < 16u; ++pass) {
                AppleUSBXHCI::ioInterrupt(nullptr, 0);
                const uint64_t passAfter = readReg64LoHi(normal + 6);
                if (!((passBefore ^ passAfter) & ~15ull) && !(normal[0] & 1u)) break;
                passBefore = passAfter;
            }
        }
        const uint64_t normalAfter = normalReady ? readReg64LoHi(normal + 6) : 0;
        const uint64_t isoAfter    = isoReady ? readReg64LoHi(iso + 6) : 0;
        return (((normalBefore ^ normalAfter) & ~15ull) != 0ull) ||
               (((isoBefore ^ isoAfter) & ~15ull) != 0ull);
    }
#endif

public:
#if defined(KIRIN_XHCI_HAS_INTR_HOOKS)
    bool start(IOService *provider) override {
        if (!AppleUSBXHCI::start(provider)) return false;
        nanoseconds_to_absolutetime(20000000ULL, &idleWindowAbs);
        lastActivityAbs = mach_absolute_time();
        IOWorkLoop *loop = getWorkLoop();
        secondaryIsoSource = IOFilterInterruptEventSource::filterInterruptEventSource(
            this, secondaryIsoAction, secondaryIsoFilter, nullptr, 2);
        secondaryTimer = IOTimerEventSource::timerEventSource(this, secondaryTimerAction);
        if (!loop || !secondaryIsoSource || !secondaryTimer ||
            loop->addEventSource(secondaryIsoSource) != kIOReturnSuccess ||
            loop->addEventSource(secondaryTimer) != kIOReturnSuccess) {
            if (secondaryTimer && secondaryTimer->getWorkLoop()) secondaryTimer->getWorkLoop()->removeEventSource(secondaryTimer);
            if (secondaryIsoSource && secondaryIsoSource->getWorkLoop()) secondaryIsoSource->getWorkLoop()->removeEventSource(secondaryIsoSource);
            OSSafeReleaseNULL(secondaryTimer);
            OSSafeReleaseNULL(secondaryIsoSource);
            AppleUSBXHCI::stop(provider);
            return false;
        }
        __atomic_store_n(&secAttached, 1u, __ATOMIC_RELEASE);
        secondaryTimer->setTimeoutMS(4);
        return true;
    }

    void stop(IOService *provider) override {
        __atomic_store_n(&secAttached, 0u, __ATOMIC_RELEASE);
        if (secondaryTimer) {
            secondaryTimer->disable();
            secondaryTimer->cancelTimeout();
            if (IOWorkLoop *loop = secondaryTimer->getWorkLoop()) loop->removeEventSource(secondaryTimer);
            OSSafeReleaseNULL(secondaryTimer);
        }
        if (secondaryIsoSource) {
            secondaryIsoSource->disable();
            if (IOWorkLoop *loop = secondaryIsoSource->getWorkLoop()) loop->removeEventSource(secondaryIsoSource);
            OSSafeReleaseNULL(secondaryIsoSource);
        }
        AppleUSBXHCI::stop(provider);
    }

    IOReturn ringDoorbell(uint32_t slot, uint32_t target) override {
        __asm__ volatile("dmb oshst" ::: "memory");
        const IOReturn result = AppleUSBXHCI::ringDoorbell(slot, target);
        if (result == kIOReturnSuccess) {
            __atomic_store_n(&lastDbAbs, mach_absolute_time(), __ATOMIC_RELEASE);
        }
        return result;
    }
#endif

    uint32_t XHCI_DESIRED_POWER() override { return 3; }

    uint64_t XHCI_READ64(void *base, uint32_t offset) override {
        volatile uint32_t *at = reinterpret_cast<volatile uint32_t *>(static_cast<uint8_t *>(base) + offset);
        const uint64_t low = at[0];
        return low | (static_cast<uint64_t>(at[1]) << 32);
    }

    void XHCI_WRITE64(void *base, uint32_t offset, uint64_t value) override {
        volatile uint32_t *at = reinterpret_cast<volatile uint32_t *>(static_cast<uint8_t *>(base) + offset);
        at[0] = static_cast<uint32_t>(value);
        mmioBarrier();
        at[1] = static_cast<uint32_t>(value >> 32);
        mmioBarrier();
    }
};

OSDefineMetaClassAndStructors(KirinXhci, AppleUSBXHCI)

namespace {

static KirinXhciNub *gHostNub = nullptr;
static KirinXhci *gHost = nullptr;

static void attachNubPower(IOService *nub) {
    static IOPMPowerState states[2] = {
        {1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0},
        {1, kIOPMPowerOn | kIOPMDeviceUsable, kIOPMPowerOn, kIOPMPowerOn, 0, 0, 0, 0, 0, 0, 0, 0},
    };
    nub->PMinit();
    IOService::getPlatform()->joinPMtree(nub);
    nub->registerPowerDriver(nub, states, 2);
    nub->changePowerStateTo(1);
}

} // namespace

extern "C" bool kirin_xhci_publish(void) {
    if (!mapXhciRegs()) {
        IOLog("l420x-usb: failed to map xHCI MMIO at 0x%llx\n", (unsigned long long)kXhciBase);
        return false;
    }
    const uint32_t cap0 = gXhciRegs.va[0];
    const uint32_t hcs1 = gXhciRegs.va[1];
    const uint32_t hcc1 = gXhciRegs.va[0x10 / 4];
    IOLog("l420x-usb: xHCI mapped at 0x%llx cap=0x%08x hcs1=0x%08x hcc1=0x%08x (slots=%u intrs=%u ports=%u)\n",
          (unsigned long long)kXhciBase, cap0, hcs1, hcc1,
          hcs1 & 0xffu, (hcs1 >> 8) & 0x7ffu, (hcs1 >> 24) & 0xffu);

    // Clear UEFI/BIOS Legacy Support ownership semaphore (USBLEGSUP bit 16) on ARM64
    // where there is no x86 SMM handler to respond to OS Owned (bit 24).
    uint32_t xecp = ((hcc1 >> 16) & 0xffffu) * 4u;
    for (unsigned hop = 0; xecp != 0u && xecp + 8u <= kXhciSize && hop < 32u; ++hop) {
        volatile uint32_t *ec = gXhciRegs.va + xecp / 4u;
        const uint32_t val = ec[0];
        const uint32_t capId = val & 0xffu;
        const uint32_t nextOff = ((val >> 8) & 0xffu) * 4u;
        if (capId == 1u) {
            const uint32_t wanted = (val & ~(1u << 16)) | (1u << 24);
            ec[0] = wanted;
            mmioBarrier();
            ec[1] = 0u; // Disable all legacy SMIs in USBLEGCTLSTS
            mmioBarrier();
            const uint32_t after = ec[0];
            IOLog("l420x-usb: USBLEGSUP @+0x%x: 0x%08x -> 0x%08x\n", xecp, val, after);
        }
        if (nextOff == 0u) break;
        xecp += nextOff;
    }

    KirinXhciNub *nub = OSTypeAlloc(KirinXhciNub);
    IODeviceMemory *range = IODeviceMemory::withRange(kXhciBase, kXhciSize);
    OSArray *ranges = range ? OSArray::withObjects((const OSObject **)&range, 1) : nullptr;
    OSData *zero = OSData::withBytes("\0\0\0\0", 4);
    bool done = false;

    if (nub && nub->init() && ranges && zero) {
        nub->setDeviceMemory(ranges);
        nub->setName("usb-host0");
        nub->setProperty("bus-number", zero);
        nub->setProperty("kUSBWakeExtraCurrentLimit", 1000ULL, 32);
        if (nub->attach(IOService::getPlatform())) {
            attachNubPower(nub);
            nub->registerService();
            KirinXhci *host = OSTypeAlloc(KirinXhci);
            if (host && host->init() && host->attach(nub)) {
                done = host->start(nub);
                if (!done) {
                    IOLog("l420x-usb: KirinXhci::start() failed\n");
                    host->detach(nub);
                } else {
                    gHost = host;
                    gHostNub = nub;
                    host->makeUsable();
                    (void)host->changePowerStateTo(3);
                    (void)host->changePowerStateToPriv(3);
                    for (unsigned w = 0; w < 20 && host->getPowerState() < 3; ++w) IOSleep(10);
                    if (host->getPowerState() < 3) {
                        (void)host->powerStateWillChangeTo(kIOPMPowerOn, 3, host);
                        (void)host->setPowerState(3, host);
                        (void)host->powerStateDidChangeTo(kIOPMPowerOn, 3, host);
                    }
                    IOLog("l420x-usb: KirinXhci started! powerState=%lu irqs=%u\n",
                          host->getPowerState(), gIrqCount);
                }
            }
            OSSafeReleaseNULL(host);
        }
    }
    OSSafeReleaseNULL(ranges);
    OSSafeReleaseNULL(range);
    OSSafeReleaseNULL(zero);
    if (!done && nub) {
        nub->terminate(kIOServiceSynchronous);
        nub->PMstop();
        nub->release();
    }
    return done;
}
