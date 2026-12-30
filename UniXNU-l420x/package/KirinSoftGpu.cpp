// SPDX-License-Identifier: BSD-2-Clause-Patent
// KirinSoftGpu: IOAccelerator publisher (AGXAccelerator) for Huawei Qingyun L420x (Kirin 9000C) macOS 27.3.
// Publishes AGXAccelerator : IOAccelerator on IOResources with MetalPluginName=NativeAdrenoMetal and
// MetalPluginClassName=NativeAdrenoMetalDevice so Metal.framework / IOGPU.framework loads our arm64e
// NativeAdrenoMetal.bundle (metal2vulkan + Mesa lavapipe CPU Vulkan 1.4 ICD) in WindowServer and apps,
// while NativeLegacyDisplay scans out rendered BGRA IOSurfaces directly to L420x's 2880x1920 GOP framebuffer.
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <IOKit/IOService.h>
#include <IOKit/IOUserClient.h>
#include <IOKit/IOKitKeys.h>
#include <libkern/OSKextLib.h>
#include <libkern/OSAtomic.h>
#include <libkern/c++/OSMetaClass.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSString.h>
#include <libkern/c++/OSSymbol.h>
#include <kern/clock.h>
#include <kern/thread.h>
#include <kern/thread_call.h>
#include <sys/proc.h>
#include <pexpert/pexpert.h>

extern "C" void proc_selfname(char *buf, int size);
extern "C" void l420x_soft_gpu_probe(void);

static const char kAccelClassName[] = "AGXAccelerator";
static const char kAccelBaseName[] = "IOAccelerator";
static const char kAccelBaseKext[] = "com.apple.iokit.IOGraphicsFamily";
static const char kAccelPluginName[] = "NativeAdrenoMetal";
static const char kAccelPluginClassName[] = "NativeAdrenoMetalDevice";

static void
soft_wait_for_launchd(const char *who)
{
	for (unsigned tick = 0; tick < 360; tick++) {
		proc_t init = proc_find(1);
		char name[20] = {};
		if (init != nullptr) {
			proc_name(1, name, sizeof(name));
			proc_rele(init);
		}
		if (!strcmp(name, "launchd")) {
			IOLog("%s: launchd running (%u ms): publishing AGXAccelerator\n", who, tick * 500);
			IOSleep(500);
			return;
		}
		IOSleep(500);
	}
	IOLog("%s: launchd wait timed out after 180s: publishing AGXAccelerator anyway\n", who);
}

class KirinSoftAccelerator : public IOService
{
public:
	class MetaClass : public OSMetaClass
	{
public:
		MetaClass(const OSMetaClass *base);
		virtual OSObject *alloc() const APPLE_KEXT_OVERRIDE;
	};
	static MetaClass *gMeta;

	KirinSoftAccelerator(void);
	virtual const OSMetaClass *getMetaClass() const APPLE_KEXT_OVERRIDE;
	virtual bool start(IOService *provider) APPLE_KEXT_OVERRIDE;
	using IOService::newUserClient;
	virtual IOReturn newUserClient(task_t owningTask, void *securityID, UInt32 type, OSDictionary *properties,
	    IOUserClient **handler) APPLE_KEXT_OVERRIDE;
	using IOService::copyProperty;
	virtual OSObject *copyProperty(const OSSymbol *key) const APPLE_KEXT_OVERRIDE;
	virtual OSObject *copyProperty(const OSString *key) const APPLE_KEXT_OVERRIDE;
	virtual OSObject *copyProperty(const char *key) const APPLE_KEXT_OVERRIDE;
protected:
	virtual ~KirinSoftAccelerator() APPLE_KEXT_OVERRIDE;
	_OS_ADD_OPERATOR_PROTO
};

KirinSoftAccelerator::MetaClass *KirinSoftAccelerator::gMeta;
static uint8_t soft_meta_storage[sizeof(KirinSoftAccelerator::MetaClass)]
__attribute__((aligned(alignof(KirinSoftAccelerator::MetaClass))));

KirinSoftAccelerator::MetaClass::MetaClass(const OSMetaClass *base)
    : OSMetaClass(kAccelClassName, base, sizeof(KirinSoftAccelerator))
{
}

OSObject *
KirinSoftAccelerator::MetaClass::alloc() const
{
	return new KirinSoftAccelerator;
}

KirinSoftAccelerator::KirinSoftAccelerator(void) : IOService(gMeta)
{
	gMeta->instanceConstructed();
}

KirinSoftAccelerator::~KirinSoftAccelerator()
{
}

const OSMetaClass *
KirinSoftAccelerator::getMetaClass() const
{
	return gMeta;
}

OSDefineOperatorMethods(KirinSoftAccelerator)

static IOLock *gTextLock;
static thread_call_t gTextFlushCall;
static char gTextProc[20];
static char gTextLine[96];
static unsigned gTextLen;
static volatile SInt32 gLoggedTexts;
static void soft_text_timer_cb(thread_call_param_t, thread_call_param_t);

bool
KirinSoftAccelerator::start(IOService *provider)
{
	if (!IOService::start(provider)) {
		return false;
	}
	if (!gTextLock) {
		gTextLock = IOLockAlloc();
	}
	if (!gTextFlushCall) {
		gTextFlushCall = thread_call_allocate(soft_text_timer_cb, nullptr);
	}
	setName(kAccelClassName);
	OSString *plugin = OSDynamicCast(OSString, getProperty("MetalPluginName"));
	registerService();
	IOLog("l420x-gpu: AGXAccelerator registered on %s (MetalPluginName=%s, lavapipe CPU Vulkan)\n",
	    provider->getName(), plugin ? plugin->getCStringNoCopy() : "missing");
	return true;
}

// Decodes NativeAdrenoMetalPlugin.mm progress & streamText diagnostic markers (type 0x4147xxxx).
// streamText / streamText7 in NativeAdrenoUserTest.h:
//   mark(0x7fff) or mark(0x7ffe) -> start a new line
//   mark(0x7000 | ch)            -> append 1 ASCII byte (no trailing end marker)

static void
soft_flush_text_locked(void)
{
	if (gTextLen > 0 && OSIncrementAtomic(&gLoggedTexts) < 64) {
		IOLog("l420x-gpu: [%s] %s\n", gTextProc[0] ? gTextProc : "?", gTextLine);
	}
	gTextLen = 0;
	gTextLine[0] = '\0';
}

static void
soft_text_timer_cb(thread_call_param_t, thread_call_param_t)
{
	if (!gTextLock) {
		return;
	}
	IOLockLock(gTextLock);
	soft_flush_text_locked();
	IOLockUnlock(gTextLock);
}

IOReturn
KirinSoftAccelerator::newUserClient(task_t, void *, UInt32 type, OSDictionary *, IOUserClient **handler)
{
	static volatile SInt32 logged_opens;
	static volatile SInt32 logged_marks;
	if (handler) {
		*handler = nullptr;
	}
	if ((type >> 16) == 0x4147u) {
		const uint32_t val = type & 0xffffu;
		if (val == 0x7fffu || val == 0x7ffeu) {
			if (gTextLock) {
				IOLockLock(gTextLock);
				soft_flush_text_locked();
				proc_selfname(gTextProc, sizeof(gTextProc));
				IOLockUnlock(gTextLock);
			}
		} else if (val >= 0x7020u && val <= 0x707eu) {
			if (gTextLock) {
				IOLockLock(gTextLock);
				if (!gTextProc[0]) {
					proc_selfname(gTextProc, sizeof(gTextProc));
				}
				if (gTextLen + 1 < sizeof(gTextLine)) {
					gTextLine[gTextLen++] = (char)(val & 0x7fu);
					gTextLine[gTextLen] = '\0';
				}
				IOLockUnlock(gTextLock);
				if (gTextFlushCall) {
					uint64_t deadline = 0;
					clock_interval_to_deadline(50, kMillisecondScale, &deadline);
					thread_call_enter_delayed(gTextFlushCall, deadline);
				}
			}
		} else if ((val >= 0x6700u && val <= 0x6effu) && OSIncrementAtomic(&logged_marks) < 1024) {
			char proc[20] = {};
			proc_selfname(proc, sizeof(proc));
			IOLog("l420x-gpu: [%s] mark 0x%04x\n", proc, val);
		}
		return kIOReturnUnsupported;
	}
	if (OSIncrementAtomic(&logged_opens) < 256) {
		char proc[20] = {};
		proc_selfname(proc, sizeof(proc));
		IOLog("l420x-gpu: [%s] open type %#x -> kIOReturnUnsupported (CPU scanout active)\n", proc, (unsigned)type);
	}
	return kIOReturnUnsupported;
}

static void
soft_note_read(const char *key)
{
	static volatile SInt32 logged;
	if (!key || strcmp(key, "MetalPluginName") || OSIncrementAtomic(&logged) >= 32) {
		return;
	}
	char name[20] = {};
	proc_selfname(name, sizeof(name));
	IOLog("l420x-gpu: [%s] discovered MetalPluginName\n", name);
}

OSObject *
KirinSoftAccelerator::copyProperty(const OSSymbol *key) const
{
	soft_note_read(key ? key->getCStringNoCopy() : nullptr);
	return IORegistryEntry::copyProperty(key);
}

OSObject *
KirinSoftAccelerator::copyProperty(const OSString *key) const
{
	soft_note_read(key ? key->getCStringNoCopy() : nullptr);
	return IORegistryEntry::copyProperty(key);
}

OSObject *
KirinSoftAccelerator::copyProperty(const char *key) const
{
	soft_note_read(key);
	return IORegistryEntry::copyProperty(key);
}

static bool
soft_set_str(OSDictionary *dictionary, const char *key, const char *value)
{
	OSString *v = OSString::withCString(value);
	bool ok = v != nullptr && dictionary->setObject(key, v);
	OSSafeReleaseNULL(v);
	return ok;
}

static bool
soft_set_sym(OSDictionary *dictionary, const char *key, const char *value)
{
	const OSSymbol *v = OSSymbol::withCString(value);
	bool ok = v != nullptr && dictionary->setObject(key, v);
	OSSafeReleaseNULL(v);
	return ok;
}

static void
soft_worker(void *, wait_result_t)
{
	soft_wait_for_launchd("l420x-gpu");
	const char *why = nullptr;
	const OSSymbol *name = OSSymbol::withCStringNoCopy(kAccelBaseName);
	const OSMetaClass *base = name ? OSMetaClass::getMetaClassWithName(name) : nullptr;
	if (name && !base) {
		OSReturn r = OSKextLoadKextWithIdentifier(kAccelBaseKext);
		base = OSMetaClass::getMetaClassWithName(name);
		IOLog("l420x-gpu: %s load (%#x): %s %s\n", kAccelBaseKext, r, kAccelBaseName, base ? "found" : "MISSING");
	}
	OSSafeReleaseNULL(name);
	OSDictionary *properties = nullptr;
	KirinSoftAccelerator *accelerator = nullptr;
	IOService *parent = IOService::getResourceService();
	do {
		if (!base) {
			why = "no IOAccelerator class";
			break;
		}
		if (base->getSuperClass() != IOService::metaClass || base->getClassSize() != sizeof(IOService) ||
		    sizeof(KirinSoftAccelerator) != sizeof(IOService)) {
			why = "IOAccelerator size/superclass mismatch";
			break;
		}
		void *handle = OSMetaClass::preModLoad(kOSKextKernelIdentifier);
		if (!handle) {
			why = "preModLoad";
			break;
		}
		KirinSoftAccelerator::MetaClass *meta = ::new (soft_meta_storage) KirinSoftAccelerator::MetaClass(base);
		if (OSMetaClass::postModLoad(handle) != kOSReturnSuccess) {
			why = "postModLoad";
			break;
		}
		KirinSoftAccelerator::gMeta = meta;
		properties = OSDictionary::withCapacity(6);
		if (!properties ||
		    !soft_set_sym(properties, "IOClass", kAccelClassName) ||
		    !soft_set_sym(properties, kIOMatchCategoryKey, kAccelBaseName) ||
		    !soft_set_str(properties, "MetalPluginName", kAccelPluginName) ||
		    !soft_set_str(properties, "MetalPluginClassName", kAccelPluginClassName) ||
		    !soft_set_str(properties, "NativeSandboxGrantProcess", "*")) {
			why = "properties";
			break;
		}
		accelerator = new KirinSoftAccelerator;
		if (!accelerator || !parent || !accelerator->init(properties)) {
			why = "init";
			break;
		}
		if (!accelerator->attach(parent)) {
			why = "attach";
			break;
		}
		if (!accelerator->start(parent)) {
			accelerator->detach(parent);
			why = "start";
			break;
		}
	} while (false);
	OSSafeReleaseNULL(properties);
	if (why) {
		OSSafeReleaseNULL(accelerator);
		IOLog("l420x-gpu: AGXAccelerator NOT published (%s)\n", why);
	} else {
		OSDictionary *matching = IOService::serviceMatching(kAccelBaseName);
		IOService *found = matching ? IOService::waitForMatchingService(matching, 5 * NSEC_PER_SEC) : nullptr;
		IOLog("l420x-gpu: IOServiceMatching(\"%s\") -> %s\n", kAccelBaseName,
		    found ? found->getMetaClass()->getClassName() : "none");
		OSSafeReleaseNULL(found);
		OSSafeReleaseNULL(matching);
		accelerator->release();
	}
	thread_terminate(current_thread());
}

extern "C" void
l420x_soft_gpu_probe(void)
{
	uint32_t on = 1;
	PE_parse_boot_argn("soft-gpu", &on, sizeof(on));
	if (on == 0) {
		IOLog("l420x-gpu: disabled by soft-gpu=0\n");
		return;
	}
	static volatile SInt32 started = 0;
	if (OSCompareAndSwap(0, 1, &started)) {
		thread_t thread = nullptr;
		if (kernel_thread_start(soft_worker, nullptr, &thread) == KERN_SUCCESS) {
			thread_deallocate(thread);
		}
	}
}
