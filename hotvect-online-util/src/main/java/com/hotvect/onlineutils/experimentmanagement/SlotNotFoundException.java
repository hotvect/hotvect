package com.hotvect.onlineutils.experimentmanagement;

/** The state source has no such slot; this is distinct from a failure to read state that exists. */
public final class SlotNotFoundException extends RuntimeException {
    private final String slotName;

    public SlotNotFoundException(String slotName, String detail) {
        super("EMS slot " + slotName + " was not found: " + detail);
        this.slotName = slotName;
    }

    public String slotName() {
        return slotName;
    }
}
