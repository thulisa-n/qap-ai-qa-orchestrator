# Synthetic Technique Stand-in Guide

Fictional reference notes for offline tests and CI. Every sentence here is original. This file is not a syllabus, not a certification text, and not workplace data. It exists so technique-suggestion checks can run without any licensed PDF.

## 4 Test design ideas

Short notes on choosing a design approach from the kind of proof needed.

### 4.2 Partitioning input groups

### FL-4.2.1 Equivalence groups

When a form field accepts many values that the product treats the same way, pick one representative from each treated group. Cover at least one allowed group and one rejected group. Do not rely on exhaustive values inside a single group.

A booking form with price bands is a good fit: each band is one allowed group, and values outside every band form a rejected group.

### FL-4.2.2 Why partitions help

Partitions shrink the case list while still probing each behaviour class. They pair well with explicit band tables in requirements.

## 4.3 Edges of a range

### FL-4.3.1 Boundary probes

For numeric or date limits, place cases on the lowest allowed value, the highest allowed value, and the first value just outside each edge. Prefer exact edges over mid-range samples when the risk sits at the cut-off.

A date window with a minimum notice period needs the first allowed day, the last allowed day, and one day too late.

### FL-4.3.2 Pairing with partitions

Use boundary probes on the edges of each partition. Keep the mid-group sample only when a middle value can behave differently.

## 4.4 Rules that combine conditions

### FL-4.4.1 Decision tables

When several independent conditions decide one outcome, list each condition combination that the product defines. One column per rule, one row per condition, and a clear expected result cell.

Deposit waiver rules that depend on service type and medical flag are a natural decision-table target.

### FL-4.4.2 Compact tables

Collapse columns that share the same outcome only when the requirements say those rules are equivalent. Otherwise keep them separate so a missed combination stays visible.

## 4.5 Sequences of states

### FL-4.5.1 State moves

When a booking, ticket, or order moves through named states, design cases for each allowed transition and for one rejected move from a state that must not jump ahead.

A booking that must go from held to confirmed before it can be completed needs both the happy path and a blocked skip.

### FL-4.5.2 Event coverage

Name the event that triggers each move. Cover at least one event that leaves the entity in the same state when the product says the event is ignored.

## 5 Out of scope notes

### FL-5.1 Not covered here

This stand-in guide does not describe security penetration methods, performance tuning, or accessibility audit steps. Questions about those topics should be refused by the lookup layer.
