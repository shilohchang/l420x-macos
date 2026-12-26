// SPDX-License-Identifier: BSD-2-Clause-Patent
// Huawei Qingyun L420x (Kirin 9000C) USB 3.0 xHCI probe.
#include <IOKit/IOLib.h>
#include <IOKit/IOService.h>
#include <libkern/c++/OSMetaClass.h>
#include <libkern/OSKextLib.h>
#include <pexpert/pexpert.h>
#include <kern/thread.h>
#include <mach/kmod.h>

extern kmod_info_t g_kernel_kmod_info;
extern "C" bool kirin_xhci_publish(void);
extern "C" void kirin_xhci_static_init(void) __asm__("__GLOBAL__sub_I_KirinXhci.cpp");

namespace {

void usbWorker(void *, wait_result_t) {
    IOSleep(1500);
    IOLog("l420x-usb: loading Apple USB host stack kexts\n");
    const OSReturn xhciLoaded = OSKextLoadKextWithIdentifier("com.apple.driver.usb.AppleUSBXHCI");
    const OSReturn hubLoaded  = OSKextLoadKextWithIdentifier("com.apple.driver.usb.AppleUSBHub");
    const OSReturn compLoaded = OSKextLoadKextWithIdentifier("com.apple.driver.usb.AppleUSBHostCompositeDevice");
    const OSReturn hidLoaded  = OSKextLoadKextWithIdentifier("com.apple.driver.usb.IOUSBHostHIDDevice");
    const OSReturn msdLoaded  = OSKextLoadKextWithIdentifier("com.apple.iokit.IOUSBMassStorageDriver");
    const OSReturn sbcLoaded  = OSKextLoadKextWithIdentifier("com.apple.iokit.IOSCSIBlockCommandsDevice");
    IOLog("l420x-usb: kexts xhci=0x%x hub=0x%x comp=0x%x hid=0x%x msd=0x%x sbc=0x%x\n",
          (unsigned)xhciLoaded, (unsigned)hubLoaded, (unsigned)compLoaded,
          (unsigned)hidLoaded, (unsigned)msdLoaded, (unsigned)sbcLoaded);

    if (xhciLoaded == kOSReturnSuccess || xhciLoaded == kOSKextReturnStartStopError) {
        void *handle = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
        if (handle) {
            kirin_xhci_static_init();
            if (OSMetaClass::postModLoad(handle) == kOSReturnSuccess) {
                kirin_xhci_publish();
            } else {
                IOLog("l420x-usb: OSMetaClass::postModLoad failed\n");
            }
        }
    }
    thread_terminate(current_thread());
}

} // namespace

extern "C" void l420x_usb_probe(void) {
    unsigned enabled = 0;
    if (!PE_parse_boot_argn("usb", &enabled, sizeof enabled) || !enabled) return;
    thread_t thread = nullptr;
    if (kernel_thread_start(usbWorker, nullptr, &thread) == KERN_SUCCESS) {
        thread_deallocate(thread);
    }
}
