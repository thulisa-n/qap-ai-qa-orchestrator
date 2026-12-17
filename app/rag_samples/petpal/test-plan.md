# PetPal Appointments test plan

Fictional test plan for the PetPal Appointments demo. The cases below check the invented studio rules.

## Cancellation

### TC-014 Grooming cancellation window

Covers REQ-BOOK-03. The owner has a grooming booking for Clover at Maple Whisker Studio.

| Step | Action | Expected |
| --- | --- | --- |
| 1 | Create the grooming booking for 10:00 tomorrow | The booking is stored and the 15 credit deposit is held |
| 2 | Cancel 23 hours before the start | The cancellation is refused and the deposit stays with the studio |
| 3 | Cancel 25 hours before the start | The cancellation is accepted and the deposit returns as studio credits |

### TC-015 Wellness reminder

Covers REQ-BOOK-11. Book a wellness visit for the pet Miso. On the day before the visit, the reminder names Miso, the studio, and the start time.

## Deposits

### TC-018 Nail trim without a deposit

Covers REQ-BOOK-04. Book a nail trim for Bramble. The booking is stored with no deposit, and cancelling it does not move studio credits.
