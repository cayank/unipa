#import <AppKit/AppKit.h>
#import <objc/message.h>
#import "layout/layout.h"

@protocol UnipaDateField <NSObject>
@property (readonly) NSString *placeholder;
@property (readonly) NSString *textContentType;
@property (readonly) id inputView;
@property (copy) NSString *text;
- (BOOL)isFirstResponder;
- (BOOL)resignFirstResponder;
- (void)sendActionsForControlEvents:(NSUInteger)events;
@end

@protocol UnipaUIKitDatePicker <NSObject>
@property (readonly) NSInteger datePickerMode;
@property (readonly) NSDate *minimumDate, *maximumDate;
@property (readonly) NSCalendar *calendar;
@property (readonly) NSTimeZone *timeZone;
@property (readonly) NSLocale *locale;
@property (readonly) id window;
@property (copy) NSDate *date;
- (void)sendActionsForControlEvents:(NSUInteger)events;
@end

static BOOL birthDateField(id<UnipaDateField> field) {
    NSString *label = field.placeholder;
    return [field.textContentType isEqual:@"birthdate"] ||
           [label isEqualToString:@"Doğum Tarihi"] ||
           (label && [label caseInsensitiveCompare:@"Date of birth"] == NSOrderedSame);
}

static void commitDate(id<UnipaDateField> field, id<UnipaUIKitDatePicker> source,
                       NSDate *date, NSDateFormatter *formatter) {
    if (source) {
        source.date = date;
        [source sendActionsForControlEvents:1UL << 12];
    } else {
        field.text = [formatter stringFromDate:date];
        [field sendActionsForControlEvents:1UL << 17];
        [NSNotificationCenter.defaultCenter postNotificationName:@"UITextFieldTextDidChangeNotification" object:field];
    }
    [field resignFirstResponder];
}

static void offerDateInput(id<UnipaDateField> field) {
    NSWindow *window = NSApp.keyWindow;
    if (!window || window.attachedSheet || ![field isFirstResponder]) return;
    id input = field.inputView;
    id<UnipaUIKitDatePicker> source = nil;
    if ([input isKindOfClass:NSClassFromString(@"UIDatePicker")]) {
        source = input;
        if (source.window || source.datePickerMode != 1) return;
    } else if (input || !birthDateField(field)) {
        return;
    }

    NSDateFormatter *formatter = [NSDateFormatter new];
    formatter.locale = [field.placeholder isEqualToString:@"Doğum Tarihi"]
        ? [NSLocale localeWithLocaleIdentifier:@"tr_TR"] : NSLocale.currentLocale;
    [formatter setLocalizedDateFormatFromTemplate:@"ddMMyyyy"];
    NSDatePicker *picker = [NSDatePicker new];
    picker.datePickerStyle = NSDatePickerStyleClockAndCalendar;
    picker.datePickerElements = NSDatePickerElementFlagYearMonthDay;
    if (source.calendar) picker.calendar = source.calendar;
    if (source.timeZone) picker.timeZone = source.timeZone;
    picker.locale = source.locale ?: formatter.locale;
    picker.minDate = source.minimumDate;
    picker.maxDate = source ? source.maximumDate : NSDate.date;
    picker.dateValue = source.date ?: [formatter dateFromString:field.text ?: @""] ?: NSDate.date;
    [picker sizeToFit];

    NSAlert *sheet = [NSAlert new];
    sheet.messageText = field.placeholder.length ? field.placeholder : @"Select date";
    BOOL turkish = [formatter.locale.languageCode isEqual:@"tr"];
    [sheet addButtonWithTitle:turkish ? @"Seç" : @"Select"];
    [sheet addButtonWithTitle:turkish ? @"Vazgeç" : @"Cancel"];
    sheet.accessoryView = picker;
    [sheet beginSheetModalForWindow:window completionHandler:^(NSModalResponse result) {
        if (result == NSAlertFirstButtonReturn) commitDate(field, source, picker.dateValue, formatter);
        else [field resignFirstResponder];
    }];
}

__attribute__((constructor)) static void installDateInput(void) {
    @autoreleasepool {
        if (unipaPreferredWindowSize().width <= 0) return;
        [NSNotificationCenter.defaultCenter addObserverForName:@"UITextFieldTextDidBeginEditingNotification"
            object:nil queue:NSOperationQueue.mainQueue usingBlock:^(NSNotification *note) {
                id field = note.object;
                if (![field isKindOfClass:NSClassFromString(@"UITextField")]) return;
                dispatch_async(dispatch_get_main_queue(), ^{ offerDateInput(field); });
            }];
    }
}
