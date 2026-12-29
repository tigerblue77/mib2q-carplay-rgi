/*
 * PhoneSettings - the CarPlay settings, as the page on the phone shows and changes them.
 *
 * It has no list of its own: it reads the rows of the menu that is on the MMI, with their texts in
 * the car's language, and changes one the way a press on the MMI does (ChoiceModel.itemSelected).
 * A row added to the menu is on the page too. HMI thread only.
 *
 * Java 1.4 / Foundation 1.1: no generics, autoboxing, or enhanced-for.
 *
 * Copyright (c) 2026 LuKa (@LuKa_dev)
 */
package com.luka.carplay.connectivity;

import de.audi.atip.hmi.HMIService;
import de.audi.atip.hmi.model.ChoiceModel;
import de.esolutions.hmi.widgets.audi.evo.widgets.menu.MenuItemController;
import java.util.ArrayList;
import java.util.List;

final class PhoneSettings {

    interface Texts {
        String getText(int id);
    }

    /** Would cut the phone off from the page, or decide how it connects: on the MMI only. */
    private static final int[] MMI_ONLY = new int[]{
        CarPlaySettingsUi.MODEL_WIRELESS_CARPLAY, CarPlaySettingsUi.MODEL_USB_CARPLAY,
        CarPlaySettingsUi.MODEL_WIFI_INTERNET };

    private static HMIService hmi;
    private static Texts texts;
    private static MenuItemController[] rows = new MenuItemController[0];

    private PhoneSettings() { }

    /** The menu was built: keep its rows, whatever page of it is shown later. */
    static void menuBuilt(HMIService service, Texts source, List children) {
        ArrayList kept = new ArrayList();
        for (int i = 0; children != null && i < children.size(); i++) {
            Object child = children.get(i);
            if (!(child instanceof MenuItemController)) continue;
            MenuItemController item = (MenuItemController) child;
            if (item.getType() == MenuItemController.TYPE_LABEL || isShown(item)) kept.add(item);
        }
        hmi = service;
        texts = source;
        rows = (MenuItemController[]) kept.toArray(new MenuItemController[kept.size()]);
    }

    private static boolean isShown(MenuItemController item) {
        if (item.getType() != MenuItemController.TYPE_CHECKBOX
            && item.getType() != MenuItemController.TYPE_COMBO_BOX) return false;
        for (int i = 0; i < MMI_ONLY.length; i++) {
            if (MMI_ONLY[i] == item.getModelID()) return false;
        }
        return true;
    }

    /**
     * One line for each row, then "rows=end":
     *   row=section TAB label
     *   row=id TAB 1 if it can be changed TAB value TAB label TAB hint [TAB choice]...
     * A row without choices is on (1) or off (0).
     */
    static String describe() {
        StringBuffer out = new StringBuffer();
        for (int i = 0; i < rows.length; i++) {
            MenuItemController item = rows[i];
            if (item.getType() == MenuItemController.TYPE_LABEL) {
                out.append("row=section");
                text(out, item.getLabelId());
            } else {
                ChoiceModel model = model(item);
                if (model == null) continue;
                out.append("row=").append(item.getModelID());
                out.append('\t').append(item.isEnabled() ? 1 : 0);
                out.append('\t').append(model.getValue());
                text(out, item.getLabelId());
                text(out, item.getInfolineTextIdEnabled());
                int[] choices = choices(item);
                for (int c = 0; c < choices.length; c++) text(out, choices[c]);
            }
            out.append('\n');
        }
        return out.append("rows=end").toString();
    }

    /** Refuses what a press on the MMI could not do. */
    static boolean set(int id, int value) {
        for (int i = 0; i < rows.length; i++) {
            MenuItemController item = rows[i];
            if (item.getType() == MenuItemController.TYPE_LABEL || item.getModelID() != id) continue;
            int count = item.getType() == MenuItemController.TYPE_CHECKBOX ? 2 : choices(item).length;
            ChoiceModel model = model(item);
            if (model == null || !item.isEnabled() || value < 0 || value >= count) return false;
            if (model.getValue() != value) model.itemSelected(value, 0);
            return true;
        }
        return false;
    }

    private static int[] choices(MenuItemController item) {
        int[] ids = item.getType() == MenuItemController.TYPE_COMBO_BOX ? item.getTextIds() : null;
        return ids != null ? ids : new int[0];
    }

    private static ChoiceModel model(MenuItemController item) {
        Object model = hmi != null ? hmi.getModel(item.getModelID()) : null;
        return model instanceof ChoiceModel ? (ChoiceModel) model : null;
    }

    private static void text(StringBuffer out, int id) {
        String s = id > 0 ? texts.getText(id) : null;
        out.append('\t');
        if (s != null) out.append(s.replace('\t', ' ').replace('\n', ' ').replace('\r', ' '));
    }
}
