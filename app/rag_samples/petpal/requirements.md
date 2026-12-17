# PetPal Appointments

Fictional requirements for the PetPal Appointments demo. Maple Whisker Studio books grooming, nail trims, and wellness visits. The studio, the pets, and the owners in this file are invented.

## Booking

An owner picks one studio, one service, and a start time. A booking holds one pet.

### REQ-BOOK-03 Cancellation window

The grooming cancellation window is 24 hours before the appointment start. Nail trims and wellness visits use the shorter notice in the table. Studio staff may waive the grooming window when the pet is booked for a medical visit.

| Service | Notice before start |
| --- | --- |
| Grooming | 24 hours |
| Nail trim | 4 hours |
| Wellness visit | 12 hours |

Cancelling inside the window leaves the deposit with the studio. Cancelling outside the window returns the deposit as studio credits.

### REQ-BOOK-04 Deposit

A grooming booking holds a deposit of 15 studio credits. The deposit is returned when the owner cancels outside the window in REQ-BOOK-03. A nail trim holds no deposit.

## Reminders

### REQ-BOOK-11 Day-before reminder

The studio sends a reminder on the day before a wellness visit. The reminder names the pet, the studio, and the start time. It does not include a payment link.

## Fees

Walk-in nail trims are listed below. Booked visits use the deposit rules instead of this table.

| Visit | Credits |
| --- | --- |
| Nail trim, small pet | 8 |
| Nail trim, large pet | 12 |
| Late arrival, any service | 3 |

## Examples

A grooming booking request uses this shape.

```json
{
  "service": "grooming",
  "pet_name": "Clover",
  "studio": "Maple Whisker Studio",
  "notice_hours": 24
}
```
