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
#include <vm/vm_map.h>
#include <vm/memory_types.h>
#include <pexpert/pexpert.h>

extern "C" {
int armcpu_spi_attach(uint32_t intid, bool edge, void (*fn)(void *), void *arg, uint32_t *count, uint64_t *last);
int armcpu_spi_mask(uint32_t intid, bool masked);
vm_offset_t phystokv(uint64_t pa);
boolean_t pmap_valid_address(uint64_t pa);
}

namespace {

constexpr uint64_t kXhciBase = 0xEFC00000ULL;
constexpr uint64_t kXhciSize = 0x8000ULL;
constexpr uint32_t kXhciIrq  = 172u; // GICv3 INTID 172 (SPI 140, Level ActiveHigh)

static inline void mmioBarrier() {
    __asm__ volatile("dsb sy" ::: "memory");
}

static void cacheCleanInvPa(uint64_t pa, size_t len) {
    if (!pa || !len || !pmap_valid_address(pa)) return;
    const uintptr_t start = static_cast<uintptr_t>(phystokv(pa)) & ~63ull;
    const uintptr_t end   = (static_cast<uintptr_t>(phystokv(pa)) + len + 63ull) & ~63ull;
    __asm__ volatile("dsb ish" ::: "memory");
    for (uintptr_t a = start; a < end; a += 64u) {
        __asm__ volatile("dc civac, %0" :: "r"(a) : "memory");
    }
    __asm__ volatile("dsb sy" ::: "memory");
}

static void cacheInvPa(uint64_t pa, size_t len) {
    if (!pa || !len || !pmap_valid_address(pa)) return;
    const uintptr_t start = static_cast<uintptr_t>(phystokv(pa)) & ~63ull;
    const uintptr_t end   = (static_cast<uintptr_t>(phystokv(pa)) + len + 63ull) & ~63ull;
    __asm__ volatile("dsb ish" ::: "memory");
    for (uintptr_t a = start; a < end; a += 64u) {
        __asm__ volatile("dc ivac, %0" :: "r"(a) : "memory");
    }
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
static uint32_t gCapLen = 0x20u;
static uint32_t gDbOff  = 0x480u; // real hardware DBOFF from capability register +0x14
static uint32_t gRtsOff = 0x440u; // real hardware RTSOFF from capability register +0x18
constexpr uint32_t kVirtDbOff = 0x1000u; // non-overlapping virtual DBOFF advertised to AppleUSBXHCI
static uint64_t gDcbaaPa = 0;
static uint64_t gCrcrPa  = 0;
static uint64_t gErstbaPa = 0;
static uint64_t gEventRingPa = 0;
static uint32_t gEventRingBytes = 0;
static uint32_t gErDeqIdx = 0;
static uint32_t gErCycle  = 1;
static bool gCtx64 = true; // HCCPARAMS1.CSZ (bit 2): true on Kirin 9000C (0x0228ffed)

static uint32_t gSeenCmdSig[256] = {};
static uint64_t gSlotDevCtxPa[65] = {};
static uint64_t gEpRingPa[65][32] = {};
static uint64_t gEpSoftDeq[65][32] = {};

struct InFlightBuf {
    uint64_t pa;
    uint32_t len;
    uint8_t  slot;
    uint8_t  dci;
};
static InFlightBuf gInBufs[64] = {};

static void clearInboundBufsForEp(uint32_t slot, uint32_t dci) {
    for (uint32_t i = 0; i < 64u; ++i) {
        if (gInBufs[i].len && gInBufs[i].slot == slot && (dci == 0u || gInBufs[i].dci == dci)) {
            gInBufs[i].len = 0;
            gInBufs[i].pa = 0;
        }
    }
}

static void trackInboundBuf(uint32_t slot, uint32_t dci, uint64_t pa, uint32_t len) {
    if (!pa || !len || len > 1048576u || !pmap_valid_address(pa)) return;
    for (uint32_t i = 0; i < 64u; ++i) {
        if (gInBufs[i].len == 0u) {
            gInBufs[i] = {pa, len, static_cast<uint8_t>(slot), static_cast<uint8_t>(dci)};
            return;
        }
    }
    // Fallback overwrite if all 64 slots are occupied
    static uint32_t rr = 0;
    gInBufs[(rr++) & 63u] = {pa, len, static_cast<uint8_t>(slot), static_cast<uint8_t>(dci)};
}

static void consumeEventRingDma() {
    if (!gEventRingPa || !gEventRingBytes || !pmap_valid_address(gEventRingPa)) return;
    cacheInvPa(gEventRingPa, gEventRingBytes);
    const uint32_t total = gEventRingBytes / 16u;
    if (!total) return;
    const uint32_t *er = reinterpret_cast<const uint32_t *>(phystokv(gEventRingPa));
    for (uint32_t step = 0; step < total; ++step) {
        const uint32_t w3 = er[gErDeqIdx * 4u + 3u];
        if ((w3 & 1u) != gErCycle) break;
        const uint32_t evType = (w3 >> 10) & 0x3fu;
        const uint32_t evSlot = w3 >> 24;
        if (evType == 32u) {
            // Transfer Event: invalidate and release completed inbound DMA buffers for (slot, dci)
            const uint32_t evDci = (w3 >> 16) & 0x1fu;
            for (uint32_t i = 0; i < 64u; ++i) {
                if (gInBufs[i].len && gInBufs[i].slot == evSlot && gInBufs[i].dci == evDci) {
                    cacheInvPa(gInBufs[i].pa, gInBufs[i].len);
                    gInBufs[i].len = 0;
                    gInBufs[i].pa = 0;
                }
            }
            if (evSlot >= 1u && evSlot <= 64u && gSlotDevCtxPa[evSlot]) {
                cacheInvPa(gSlotDevCtxPa[evSlot], 4096u);
            }
        } else if (evType == 33u) {
            // Command Completion Event: invalidate Output Device Context written by hardware
            if (evSlot >= 1u && evSlot <= 64u && gSlotDevCtxPa[evSlot]) {
                cacheInvPa(gSlotDevCtxPa[evSlot], 4096u);
            }
        }
        if (++gErDeqIdx >= total) {
            gErDeqIdx = 0;
            gErCycle ^= 1u;
        }
    }
}

// IMPORTANT: Never call pmap_set_cache_attributes(VM_WIMG_WCOMB) on AppleUSBXHCI pages!
// AppleUSBXHCI accesses its IOBufferMemoryDescriptor rings via cached kernel_map PTEs, so marking
// physmap WCOMB creates mismatched cache aliases where phystokv bypasses L1/L2 cache and misses CPU writes.
// Instead keep physmap Write-Back Cached (coherent with CPU) and use explicit dc civac / dc ivac.

static void flushCoreRings(bool initEventRing) {
    if (gDcbaaPa && pmap_valid_address(gDcbaaPa)) {
        if (initEventRing) {
            const uint64_t *dcbaa = reinterpret_cast<const uint64_t *>(phystokv(gDcbaaPa));
            const uint64_t scratchArr = dcbaa[0] & ~63ull;
            if (scratchArr && pmap_valid_address(scratchArr)) {
                const uint64_t *sp = reinterpret_cast<const uint64_t *>(phystokv(scratchArr));
                for (uint32_t s = 0; s < 32u; ++s) {
                    const uint64_t spPa = sp[s] & ~4095ull;
                    if (!spPa || !pmap_valid_address(spPa)) break;
                    cacheCleanInvPa(spPa, 16384u);
                }
                cacheCleanInvPa(scratchArr, 4096u);
            }
        }
        cacheCleanInvPa(gDcbaaPa, 2048u);
    }
    if (gCrcrPa && pmap_valid_address(gCrcrPa)) {
        cacheCleanInvPa(gCrcrPa, 16384u);
    }
    if (gErstbaPa && pmap_valid_address(gErstbaPa)) {
        const uint32_t *erst = reinterpret_cast<const uint32_t *>(phystokv(gErstbaPa));
        const uint64_t erBase = (static_cast<uint64_t>(erst[0]) | (static_cast<uint64_t>(erst[1]) << 32)) & ~63ull;
        const uint32_t erLen  = (erst[2] & 0xffffu) * 16u;
        cacheCleanInvPa(gErstbaPa, 4096u);
        if (erBase && erLen && erLen <= 65536u && pmap_valid_address(erBase)) {
            gEventRingPa = erBase;
            gEventRingBytes = erLen;
            if (initEventRing) {
                gErDeqIdx = 0;
                gErCycle  = 1;
                cacheCleanInvPa(erBase, erLen);
            }
        }
    }
}

static void syncCommandDoorbell() {
    if (!gCrcrPa || !pmap_valid_address(gCrcrPa)) return;
    const uint64_t *dcbaa = (gDcbaaPa && pmap_valid_address(gDcbaaPa))
        ? reinterpret_cast<const uint64_t *>(phystokv(gDcbaaPa)) : nullptr;
    if (dcbaa) {
        cacheCleanInvPa(gDcbaaPa, 2048u);
    }
    const uint32_t *ring = reinterpret_cast<const uint32_t *>(phystokv(gCrcrPa));
    const uint32_t ctxStride = gCtx64 ? 64u : 32u;
    for (uint32_t i = 0; i < 256u; ++i) {
        const uint32_t w0 = ring[i * 4u + 0u];
        const uint32_t w1 = ring[i * 4u + 1u];
        const uint32_t w3 = ring[i * 4u + 3u];
        const uint32_t trbType = (w3 >> 10) & 0x3fu;
        if (trbType == 0u || trbType == 6u) continue;
        const uint32_t sig = (w3 ^ (w0 * 33u) ^ (w1 * 17u)) | 1u;
        if (gSeenCmdSig[i] == sig) continue;
        gSeenCmdSig[i] = sig;

        const uint64_t ptr = static_cast<uint64_t>(w0) | (static_cast<uint64_t>(w1) << 32);
        const uint32_t slot = w3 >> 24;

        if (trbType == 11u || trbType == 12u || trbType == 13u) {
            // Address Device (11) / Configure Endpoint (12) / Evaluate Context (13)
            const uint64_t inCtxPa = ptr & ~15ull;
            if (inCtxPa && pmap_valid_address(inCtxPa)) {
                uint8_t *inCtx = reinterpret_cast<uint8_t *>(phystokv(inCtxPa));
                const uint32_t *inCtrl = reinterpret_cast<const uint32_t *>(inCtx);
                uint32_t *slotCtx = reinterpret_cast<uint32_t *>(inCtx + ctxStride);
                const uint32_t origSlot2 = slotCtx[2];
                // Kirin 9000C DWC3 hardware has MaxIntrs=1: Interrupter Target >= 1 causes cc=17!
                if ((origSlot2 & (0x3ffu << 22)) != 0u) {
                    slotCtx[2] = origSlot2 & ~(0x3ffu << 22);
                }
                static volatile uint32_t cmdLogCount = 0;
                if (__atomic_fetch_add(&cmdLogCount, 1u, __ATOMIC_RELAXED) < 4u) {
                    const uint32_t *ep0 = reinterpret_cast<const uint32_t *>(inCtx + 2u * ctxStride);
                    IOLog("l420x-usb: CMD%u s=%u ic=%08x/%08x sc=%08x/%08x/%08x->%08x ep0=%08x/%08x/%08x/%08x\n",
                          trbType, slot, inCtrl[0], inCtrl[1],
                          slotCtx[0], slotCtx[1], origSlot2, slotCtx[2],
                          ep0[0], ep0[1], ep0[2], ep0[3]);
                }
                for (uint32_t ep = 0; ep < 31u; ++ep) {
                    const uint32_t dci = ep + 1u;
                    const uint32_t off = (2u + ep) * ctxStride;
                    if (off + 16u > 4096u) break;
                    const uint32_t *epCtx = reinterpret_cast<const uint32_t *>(inCtx + off);
                    const uint64_t rawDeq = static_cast<uint64_t>(epCtx[2]) |
                                            (static_cast<uint64_t>(epCtx[3]) << 32);
                    const uint64_t trDeq = rawDeq & ~15ull;
                    if (trDeq && pmap_valid_address(trDeq)) {
                        const uint64_t trPage = trDeq & ~16383ull;
                        if (slot >= 1u && slot <= 64u) {
                            gEpRingPa[slot][dci] = trPage;
                            if (inCtrl[1] & (1u << dci)) {
                                clearInboundBufsForEp(slot, dci);
                                gEpSoftDeq[slot][dci] = rawDeq & ~14ull;
                            }
                        }
                        cacheCleanInvPa(trPage, 16384u);
                    }
                }
                cacheCleanInvPa(inCtxPa, 4096u);
            }
            if (dcbaa && slot >= 1u && slot <= 64u) {
                const uint64_t devCtxPa = dcbaa[slot] & ~63ull;
                if (devCtxPa && pmap_valid_address(devCtxPa)) {
                    gSlotDevCtxPa[slot] = devCtxPa;
                    if (trbType == 11u) {
                        // Freshly zeroed Output Device Context: clean+invalidate once before hardware writes it
                        cacheCleanInvPa(devCtxPa, 4096u);
                    } else {
                        cacheInvPa(devCtxPa, 4096u);
                    }
                }
            }
        } else if (trbType == 10u) {
            // Disable Slot
            if (slot >= 1u && slot <= 64u) {
                clearInboundBufsForEp(slot, 0u);
                gSlotDevCtxPa[slot] = 0;
                for (uint32_t d = 0; d < 32u; ++d) {
                    gEpRingPa[slot][d] = 0;
                    gEpSoftDeq[slot][d] = 0;
                }
            }
        } else if (trbType == 14u || trbType == 15u) {
            // Reset Endpoint (14) / Stop Endpoint (15)
            const uint32_t dci = (w3 >> 16) & 0x1fu;
            if (slot >= 1u && slot <= 64u && dci >= 1u && dci < 32u) {
                clearInboundBufsForEp(slot, dci);
            }
        } else if (trbType == 16u) {
            // Set TR Dequeue Pointer
            const uint32_t dci = (w3 >> 16) & 0x1fu;
            const uint64_t trDeq = ptr & ~15ull;
            if (trDeq && pmap_valid_address(trDeq)) {
                const uint64_t trPage = trDeq & ~16383ull;
                if (slot >= 1u && slot <= 64u && dci >= 1u && dci < 32u) {
                    clearInboundBufsForEp(slot, dci);
                    gEpRingPa[slot][dci] = trPage;
                    gEpSoftDeq[slot][dci] = ptr & ~14ull;
                }
                cacheCleanInvPa(trPage, 16384u);
            }
        }
    }
    cacheCleanInvPa(gCrcrPa, 16384u);
}

static void syncEndpointDoorbell(uint32_t slot, uint32_t target) {
    const uint32_t dci = target & 0x1fu;
    if (!slot || slot > 64u || !dci || dci >= 32u) return;
    uint64_t devCtxPa = gSlotDevCtxPa[slot];
    if (!devCtxPa && gDcbaaPa && pmap_valid_address(gDcbaaPa)) {
        const uint64_t *dcbaa = reinterpret_cast<const uint64_t *>(phystokv(gDcbaaPa));
        devCtxPa = dcbaa[slot] & ~63ull;
        gSlotDevCtxPa[slot] = devCtxPa;
    }
    // NOTE: Per xHCI 6.2.3, Output Endpoint Context TR Dequeue Pointer in DRAM is NOT updated
    // while an endpoint remains Running, and AppleUSBXHCI recycles completed 16-TRB request chunks
    // immediately. Track our own software cursor gEpSoftDeq[slot][dci] to the Enqueue stop point!
    uint64_t rawDeq = gEpSoftDeq[slot][dci];
    if (!(rawDeq & ~15ull) && devCtxPa && pmap_valid_address(devCtxPa)) {
        cacheInvPa(devCtxPa, 4096u);
        const uint32_t ctxStride = gCtx64 ? 64u : 32u;
        const uint32_t *epCtx = reinterpret_cast<const uint32_t *>(
            reinterpret_cast<const uint8_t *>(phystokv(devCtxPa)) + dci * ctxStride);
        rawDeq = static_cast<uint64_t>(epCtx[2]) | (static_cast<uint64_t>(epCtx[3]) << 32);
    }
    uint64_t curPa = rawDeq & ~15ull;
    uint32_t cycle = static_cast<uint32_t>(rawDeq & 1ull);

    uint64_t dirtyPages[8] = {};
    uint32_t dirtyPageCount = 0;
    auto markRingPage = [&](uint64_t p) {
        if (!p || !pmap_valid_address(p)) return;
        const uint64_t pg = p & ~16383ull;
        for (uint32_t k = 0; k < dirtyPageCount; ++k) {
            if (dirtyPages[k] == pg) return;
        }
        if (dirtyPageCount < 8u) dirtyPages[dirtyPageCount++] = pg;
        else cacheCleanInvPa(pg, 16384u);
    };

    if (curPa && pmap_valid_address(curPa)) {
        for (uint32_t step = 0; step < 1024u; ++step) {
            if (!curPa || !pmap_valid_address(curPa)) break;
            markRingPage(curPa);
            uint32_t *trb = reinterpret_cast<uint32_t *>(phystokv(curPa));
            const uint32_t w3 = trb[3];
            if ((w3 & 1u) != cycle) {
                break; // Reached Enqueue Pointer!
            }
            const uint32_t trbType = (w3 >> 10) & 0x3fu;
            const uint32_t w2 = trb[2];
            // Clamp Interrupter Target [31:22] to 0 on ALL TRBs (including Link & Event Data TRBs!)
            // for Kirin 9000C DWC3 (MaxIntrs=1) so every event routes to ir0.
            if ((w2 & (0x3ffu << 22)) != 0u) {
                trb[2] = w2 & ~(0x3ffu << 22);
            }
            if (trbType == 6u) {
                // Link TRB
                if (w3 & 2u) cycle ^= 1u;
                curPa = (static_cast<uint64_t>(trb[0]) | (static_cast<uint64_t>(trb[1]) << 32)) & ~15ull;
                continue;
            }
            // Normal (1), Data Stage (3), Isoch (5) without Immediate Data (IDT bit 6)
            if ((trbType == 1u || trbType == 3u || trbType == 5u) && !(w3 & (1u << 6))) {
                const uint32_t len = w2 & 0x1ffffu;
                const uint64_t bufPa = static_cast<uint64_t>(trb[0]) | (static_cast<uint64_t>(trb[1]) << 32);
                if (bufPa && len && len <= 1048576u && pmap_valid_address(bufPa)) {
                    cacheCleanInvPa(bufPa, len);
                    const bool isIn = (trbType == 3u) ? ((w3 & (1u << 16)) != 0u) : ((dci & 1u) != 0u);
                    if (isIn) {
                        trackInboundBuf(slot, dci, bufPa, len);
                    }
                }
            }
            curPa += 16ull;
        }
        if (curPa) {
            gEpSoftDeq[slot][dci] = curPa | (cycle & 1u);
        }
    } else if (gEpRingPa[slot][dci]) {
        markRingPage(gEpRingPa[slot][dci]);
    }

    for (uint32_t k = 0; k < dirtyPageCount; ++k) {
        cacheCleanInvPa(dirtyPages[k], 16384u);
    }
}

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
        consumeEventRingDma();
        if (self && self->action) {
            self->action(self->target, self->refcon, self, 0);
        }
        // Clear xHCI USBSTS.EINT (bit 3, RW1C) after AppleUSBXHCI's filter has run so
        // DWC3 de-asserts the level-triggered GICv3 SPI 172 instead of storming 5000+ times
        // before the workloop runs on our single CPU core.
        if (gXhciRegs.va && gCapLen >= 0x20u) {
            volatile uint32_t *op = gXhciRegs.va + gCapLen / 4u;
            if (op[1] & (1u << 3)) {
                op[1] = (1u << 3);
                mmioBarrier();
            }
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
    uint32_t shadowIr[2][8] = {};

    static bool shadowSlot(void *base, uint32_t offset, uint32_t &relOut, uint32_t &irIdx, uint32_t &regIdx) {
        const uintptr_t addr = reinterpret_cast<uintptr_t>(base) + offset;
        const uintptr_t va0 = reinterpret_cast<uintptr_t>(gXhciRegs.va);
        // AppleUSBXHCI maps its own 16 KiB-aligned VA for 0xEFC00000; all Cap/Op/Rt/ExtCap regs
        // live within the first 16 KiB page (0x0000..0x3FFF), so masking with 0x3FFF is exact.
        const uint32_t rel = (va0 && addr >= va0 && addr < va0 + kXhciSize)
            ? static_cast<uint32_t>(addr - va0)
            : static_cast<uint32_t>(addr & 0x3fffu);
        relOut = rel;
        if (gRtsOff >= 0x20u && rel >= gRtsOff + 0x40u && rel < gRtsOff + 0x80u) {
            const uint32_t delta = rel - (gRtsOff + 0x40u);
            irIdx = delta / 0x20u;
            regIdx = (delta & 0x1fu) / 4u;
            return true;
        }
        return false;
    }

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
        const IOReturn result = AppleUSBXHCI::ringDoorbell(slot, target);
        if (result == kIOReturnSuccess) {
            __atomic_store_n(&lastDbAbs, mach_absolute_time(), __ATOMIC_RELEASE);
        }
        return result;
    }
#endif

    uint32_t XHCI_DESIRED_POWER() override { return 3; }

#if defined(XHCI_READ32)
    uint32_t XHCI_READ32(void *base, uint32_t offset) override {
        uint32_t rel = 0, ir = 0, reg = 0;
        if (shadowSlot(base, offset, rel, ir, reg)) {
            return shadowIr[ir][reg];
        }
        // Redirect virtual Doorbell reads (0x1000..0x13FF) to real hardware DBOFF (0x480).
        if (rel >= kVirtDbOff && rel < kVirtDbOff + 0x400u && gXhciRegs.va) {
            return gXhciRegs.va[(gDbOff + (rel - kVirtDbOff)) / 4u];
        }
        volatile uint32_t *at = reinterpret_cast<volatile uint32_t *>(static_cast<uint8_t *>(base) + offset);
        uint32_t val = *at;
        // Kirin 9000C DWC3 hardware has MaxIntrs=1, but AppleUSBXHCI::start() requires >= 3.
        // Advertise 3 interrupters; ir1/ir2 are shadowed and DWC3 delivers all events on ir0.
        if (rel == 0x4u) {
            const uint32_t intrs = (val >> 8) & 0x7ffu;
            if (intrs < 3u) {
                val = (val & ~(0x7ffu << 8)) | (3u << 8);
            }
        } else if (rel == 0x14u) {
            // Relocate DBOFF away from gRtsOff+0x40 (0x480) so virtual ir1/ir2 shadow never collides with Doorbells!
            val = kVirtDbOff;
        }
        return val;
    }
#endif

    uint64_t XHCI_READ64(void *base, uint32_t offset) override {
        uint32_t rel = 0, ir = 0, reg = 0;
        if (shadowSlot(base, offset, rel, ir, reg) && reg < 7u) {
            return static_cast<uint64_t>(shadowIr[ir][reg]) |
                   (static_cast<uint64_t>(shadowIr[ir][reg + 1u]) << 32);
        }
        volatile uint32_t *at = reinterpret_cast<volatile uint32_t *>(static_cast<uint8_t *>(base) + offset);
        const uint64_t low = at[0];
        return low | (static_cast<uint64_t>(at[1]) << 32);
    }

#if defined(XHCI_WRITE32)
    void XHCI_WRITE32(void *base, uint32_t offset, uint32_t value) override {
        uint32_t rel = 0, ir = 0, reg = 0;
        if (shadowSlot(base, offset, rel, ir, reg)) {
            shadowIr[ir][reg] = value;
            return;
        }
        // Redirect virtual Doorbell writes (0x1000..0x13FF) to real hardware DBOFF (0x480)!
        if (rel >= kVirtDbOff && rel < kVirtDbOff + 0x400u && gXhciRegs.va) {
            const uint32_t slot = (rel - kVirtDbOff) / 4u;
            if (slot == 0u) {
                syncCommandDoorbell();
            } else {
                syncEndpointDoorbell(slot, value);
            }
            __asm__ volatile("dsb sy" ::: "memory");
            gXhciRegs.va[(gDbOff + (rel - kVirtDbOff)) / 4u] = value;
            mmioBarrier();
            return;
        }
        if (rel == gCapLen && (value & 1u)) {
            flushCoreRings(true);
            IOLog("l420x-usb: RUN cmd=0x%08x dcbaa=0x%llx crcr=0x%llx erstba=0x%llx er=0x%llx(%u)\n",
                  value, (unsigned long long)gDcbaaPa, (unsigned long long)gCrcrPa,
                  (unsigned long long)gErstbaPa, (unsigned long long)gEventRingPa, gEventRingBytes);
        }
        volatile uint32_t *at = reinterpret_cast<volatile uint32_t *>(static_cast<uint8_t *>(base) + offset);
        *at = value;
        mmioBarrier();
    }
#endif

    void XHCI_WRITE64(void *base, uint32_t offset, uint64_t value) override {
        uint32_t rel = 0, ir = 0, reg = 0;
        if (shadowSlot(base, offset, rel, ir, reg) && reg < 7u) {
            shadowIr[ir][reg] = static_cast<uint32_t>(value);
            shadowIr[ir][reg + 1u] = static_cast<uint32_t>(value >> 32);
            return;
        }
        // Track core DMA ring physical addresses and flush non-coherent CPU cache before hardware reads them.
        if (rel == gCapLen + 0x30u) {
            gDcbaaPa = value & ~63ull;
            flushCoreRings(false);
        } else if (rel == gCapLen + 0x18u) {
            gCrcrPa = value & ~63ull;
            for (uint32_t i = 0; i < 256u; ++i) gSeenCmdSig[i] = 0;
            flushCoreRings(false);
        } else if (rel == gRtsOff + 0x30u) {
            gErstbaPa = value & ~63ull;
            flushCoreRings(true);
        }
        // DWC3 mixed 64-bit write order: ERSTBA writes high half first; others write low half first.
        const bool isErstba = (gRtsOff >= 0x20u) && (rel == gRtsOff + 0x30u);
        volatile uint32_t *at = reinterpret_cast<volatile uint32_t *>(static_cast<uint8_t *>(base) + offset);
        if (isErstba) {
            at[1] = static_cast<uint32_t>(value >> 32);
            mmioBarrier();
            at[0] = static_cast<uint32_t>(value);
        } else {
            at[0] = static_cast<uint32_t>(value);
            mmioBarrier();
            at[1] = static_cast<uint32_t>(value >> 32);
        }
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

static void usbEnumMonitor(void *, wait_result_t) {
    for (unsigned round = 0; round < 5; ++round) {
        IOSleep(3000);
        OSDictionary *match = IOService::serviceMatching("IOUSBHostDevice");
        OSIterator *it = match ? IOService::getMatchingServices(match) : nullptr;
        uint32_t count = 0;
        while (OSObject *obj = it ? it->getNextObject() : nullptr) {
            ++count;
            IORegistryEntry *e = OSDynamicCast(IORegistryEntry, obj);
            OSNumber *vid = e ? OSDynamicCast(OSNumber, e->getProperty("idVendor")) : nullptr;
            OSNumber *pid = e ? OSDynamicCast(OSNumber, e->getProperty("idProduct")) : nullptr;
            if (vid && pid) {
                IOLog("l420x-usb: device #%u vid=0x%04x pid=0x%04x (%s)\n",
                      count, (unsigned)vid->unsigned32BitValue(), (unsigned)pid->unsigned32BitValue(),
                      e->getName() ? e->getName() : "?");
            }
        }
        OSDictionary *mediaMatch = IOService::serviceMatching("IOMedia");
        OSIterator *mediaIt = mediaMatch ? IOService::getMatchingServices(mediaMatch) : nullptr;
        uint32_t mediaCount = 0;
        while (OSObject *mObj = mediaIt ? mediaIt->getNextObject() : nullptr) {
            ++mediaCount;
            IORegistryEntry *me = OSDynamicCast(IORegistryEntry, mObj);
            OSString *uuid = me ? OSDynamicCast(OSString, me->getProperty("UUID")) : nullptr;
            if (round == 1u && me) {
                IOLog("l420x-usb: IOMedia #%u name=%s uuid=%s\n",
                      mediaCount, me->getName() ? me->getName() : "?",
                      uuid ? uuid->getCStringNoCopy() : "-");
            }
        }
        OSSafeReleaseNULL(mediaIt);
        OSSafeReleaseNULL(mediaMatch);
        IOLog("l420x-usb: monitor round=%u devices=%u media=%u irqs=%u\n", round, count, mediaCount, gIrqCount);
        if (round == 0u && gXhciRegs.va) {
            const volatile uint32_t *op = gXhciRegs.va + gCapLen / 4u;
            IOLog("l420x-usb: portsc1=0x%08x portsc2=0x%08x sts=0x%08x\n",
                  op[0x400 / 4u], op[0x410 / 4u], op[1]);
            if (gEventRingPa && pmap_valid_address(gEventRingPa)) {
                const uint32_t *ev = reinterpret_cast<const uint32_t *>(phystokv(gEventRingPa));
                for (unsigned k = 0; k < 6u; ++k) {
                    const uint32_t w2 = ev[k * 4u + 2u], w3 = ev[k * 4u + 3u];
                    if (w2 || w3) {
                        IOLog("l420x-usb: er[%u] t=%u cc=%u s=%u w=%08x/%08x/%08x/%08x\n",
                              k, (w3 >> 10) & 0x3fu, w2 >> 24, w3 >> 24,
                              ev[k * 4u + 0u], ev[k * 4u + 1u], w2, w3);
                    }
                }
            }
        }
        OSSafeReleaseNULL(it);
        OSSafeReleaseNULL(match);
    }
    thread_terminate(current_thread());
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
    gCapLen = cap0 & 0xffu;
    gCtx64  = (hcc1 & (1u << 2)) != 0u;
    gDbOff  = gXhciRegs.va[0x14 / 4] & ~0x3u;
    gRtsOff = gXhciRegs.va[0x18 / 4] & ~0x1fu;
    IOLog("l420x-usb: xHCI mapped at 0x%llx cap=0x%08x hcs1=0x%08x hcc1=0x%08x dboff=0x%x rtsoff=0x%x (slots=%u intrs=%u ports=%u)\n",
          (unsigned long long)kXhciBase, cap0, hcs1, hcc1, gDbOff, gRtsOff,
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

    // Halt and reset the xHCI controller cleanly before handing it to AppleUSBXHCI,
    // clearing any stale UEFI DMA rings/IRQs so AppleUSBXHCI sees HCH=1 and no HSE.
    const uint32_t capLen = cap0 & 0xffu;
    if (capLen >= 0x20u && capLen <= 0x100u && !(capLen & 3u)) {
        volatile uint32_t *op = gXhciRegs.va + capLen / 4u;
        op[0] = op[0] & ~((1u << 0) | (1u << 2)); // Clear R/S and INTE
        mmioBarrier();
        for (unsigned i = 0; i < 100u && !(op[1] & 1u); ++i) IOSleep(1);
        op[0] = (1u << 1); // HCRST
        mmioBarrier();
        for (unsigned i = 0; i < 200u && ((op[0] & (1u << 1)) || (op[1] & (1u << 11))); ++i) IOSleep(1);
        // Clear W1C status bits (HSE | EINT | PCD)
        op[1] = (1u << 2) | (1u << 3) | (1u << 4);
        mmioBarrier();
        IOLog("l420x-usb: xHCI halt+reset done: cmd=0x%08x sts=0x%08x\n", op[0], op[1]);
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
                    thread_t mon = nullptr;
                    if (kernel_thread_start(usbEnumMonitor, nullptr, &mon) == KERN_SUCCESS) {
                        thread_deallocate(mon);
                    }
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
