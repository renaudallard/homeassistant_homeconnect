<p align="center">
  <img src="custom_components/homeconnect/brand/icon.png" alt="Home Connect" width="128" height="128"/>
</p>

<p align="center">
  <a href="https://github.com/renaudallard/homeassistant_homeconnect/releases/latest">
    <img src="https://img.shields.io/github/v/release/renaudallard/homeassistant_homeconnect?label=version&style=flat-square&sort=semver" alt="Latest release"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_homeconnect/releases">
    <img src="https://img.shields.io/github/downloads/renaudallard/homeassistant_homeconnect/total?style=flat-square&label=downloads" alt="Downloads"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_homeconnect/actions/workflows/validate.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_homeconnect/validate.yml?style=flat-square&label=hacs%20%2F%20hassfest" alt="Validate"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_homeconnect/actions/workflows/test.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_homeconnect/test.yml?style=flat-square&label=tests" alt="Tests"/>
  </a>
  <a href="https://www.home-assistant.io/">
    <img src="https://img.shields.io/badge/Home%20Assistant-2026.9%2B-41BDF5?logo=home-assistant&logoColor=white&style=flat-square" alt="Home Assistant"/>
  </a>
  <a href="https://hacs.xyz">
    <img src="https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=flat-square" alt="HACS"/>
  </a>
  <a href="./LICENSE">
    <img src="https://img.shields.io/github/license/renaudallard/homeassistant_homeconnect?style=flat-square" alt="License"/>
  </a>
</p>

---

Home Assistant integration for **Bosch, Siemens, Neff, Gaggenau, Thermador
and Balay appliances**, speaking both of the languages the Home Connect app
speaks: the Home Connect cloud, or the appliance itself over your own network
with no cloud in the loop. Pair the appliance with the app once, then drive it
from here.

**No developer account.** It signs in as the app itself, with the app's own
credentials, so an ordinary Home Connect login is the whole of the setup.
Nothing has to be registered anywhere and there is no client of your own to
create or keep.

**Nothing in it knows what a washing machine is.** Every appliance describes
itself, key by key, and the entities are built from that description, so a
model nobody has tried works the same way as the one this was written against.

> Unofficial. Not affiliated with, endorsed by, or supported by BSH Hausgeräte
> or any of its brands. Targets Home Assistant **2026.9 or newer**. The domain
> is `homeconnect`, which is not the `home_connect` of the integration that
> ships with Home Assistant: the two can be installed side by side, and this
> one asks for no developer registration.

## Why not the built-in integration

Home Assistant ships its own Home Connect integration. It talks only to the
cloud, through the public developer API, and knows a fixed list of keys. This
one builds its entities from the appliance's own description, and can leave
the cloud out entirely.

On a Bosch SMU6ECS12E dishwasher, the appliance describes 19 settings, 15
statuses, 22 events, 15 options and 9 commands. The built-in integration has
entities for 2 of those settings, 3 of the statuses, 4 of the events, 10 of
the options and none of the commands. Reached directly, this integration
creates 49 entities for it before the first reading arrives, and adds the
status readings as the appliance reports them.

The developer API allows 1000 requests per account and day. Past that the
account is blocked for the rest of the period, and reports against the
built-in integration show blocks of up to 86,399 seconds. Reached directly,
this integration asks the cloud only for the list of appliances, every 30
minutes: 48 requests a day, whatever the number of appliances.

## Highlights

- **Built from what the appliance says** — a command becomes a button, a
  settable flag a switch, a choice a select, a bounded number a number. No
  per-model tables, and no list of appliance types to keep up to date.
- **Only what it will accept** — an appliance also says what it will take
  right now. A washing machine offers the programmes it will run in the state
  it is in, and nothing at all while its door is open or remote control has
  not been armed at the machine itself.
- **Cloud or local** — reach the appliances through the Home Connect cloud,
  or straight over your own network with no cloud in the loop at all, or
  straight to the ones that can be reached that way and through the cloud for
  the rest. Chosen when the account is set up and changed afterwards by
  reconfiguring it, with the same entities either way.
- **Live, not polled** — through the cloud, one Server-Sent Events connection
  carries the whole account, so a cycle finishing shows up when it happens.
  Polling carries on behind it at half-hourly intervals to catch whatever a
  dropped connection missed, and drops back to every minute the moment the
  stream goes down. Straight to the appliance there is no stream to drop: each
  one holds its own connection and says what changed as it changes.
- **Careful with the quota** — the API counts every call. What a model can do
  is read once and kept between restarts, bar one more call for its commands
  each time it runs or pauses until it has listed pause and resume, or at each
  start and each time its operation state changes while it has listed none at
  all, with remote control on, and one at each look for the options of the
  programme it is on, for as long as the cloud says that programme is not on
  offer. One that fails is made again at the next look. The stream carries the changes, and a
  fresh look is only arranged when something happened that the stream cannot
  describe. Reached directly, an appliance costs nothing after the first look
  but the account listing, read every half hour to catch one being paired or
  renamed, since the appliance's own state comes over its own connection.
  When the cloud refuses a call and says how long to wait, nothing is sent
  to it until that time is up. Updating from 0.1.33 or older reads each model
  once more: local mode used to keep what it learnt under the same name as
  the cloud's, which a later move to the cloud would have taken as already
  read.
- **The words the appliance uses** — the cloud names each programme and each
  value it offers, in whatever language Home Assistant is set to, and that is
  what gets shown. Where it has not, the key says plainly enough what it is.
  An appliance talked to directly has no translations to give, so its values
  read as their keys.
- **Units from the description** — an appliance gives each thing it describes
  a number saying what it is, against a table published at the address every
  description names. That is what tells a length of time from a plain figure,
  and a name whose bounds are its length from a number whose bounds are its
  range.
- **Delayed start** — the option that sets one can only be given as a
  programme starts, so it is held here until it does and sent along with the
  start. Set it, press start, and the machine waits. It is offered as a clock,
  the hours and minutes to wait, rather than a count of seconds; a clock stops
  a second short of a full day, so a delay of exactly a day is held at that.
  One held here is forgotten when Home Assistant restarts.
  Where none is offered for the programme set by then, the start fails and says
  so rather than going at once, and the delay is dropped: the next start goes
  without it.
- **Lamps as lamps** — an appliance keeps a light as two or three separate
  settings. They are gathered into one light entity with brightness and, for
  the decorative sort, colour.

## Installing

Search for **Home Connect NG** in [HACS](https://hacs.xyz) and install it from
there. If it does not show up yet, add this repository as a custom repository
of category **Integration**, or copy `custom_components/homeconnect` into the
`custom_components` directory of your Home Assistant configuration by hand.
Either way, restart, then add **Home Connect NG** from *Settings → Devices &
services*.

An appliance announces itself on the local network as `_homeconnect._tcp`, so
Home Assistant will usually offer the integration on its own, naming whichever
appliance it heard. That only shortens the walk to the form: what an appliance
shouts says it is there and what sort it is, and nothing that would let anyone
talk to it. The account is what authorises that.

The flow shows an address. Open it, sign in with the account the app uses, and
the browser ends on a Home Connect page built to hand a phone the session,
which may show a QR code. Ignore what it shows and take the address out of the
address bar. It carries a one time code, worth nothing to anybody without the
secret this generated before it handed out the first address.

That page can be handed the answer in either of two shapes, as a plain
parameter or with the whole hand-off encoded into one argument, and both are
read. So is a bare code, for anybody who has picked it out themselves.

There is no way to skip the browser. The sign in page is behind a captcha and
says so in as many words to anything that tries without one: *please activate
JavaScript in order to progress*.

That is the only time you sign in. The tokens go into the config entry and are
renewed in the background from then on.

Tokens are written into the config entry and renewed in the background. If they
stop working, Home Assistant asks you to sign in again rather than failing
quietly, and the live stream waits for that rather than asking the cloud every
half minute for a token it will not give. It has to be the same account:
signing in as somebody else is refused rather than quietly pointing the entry
at another household's appliances.

An appliance unpaired in the app stops being listed, and its device is taken
away on the next look. Where that leaves none at all, it takes two looks in a
row, which can be half an hour apart: a cloud in trouble can answer with an
empty list too.

## What you get

| The appliance says | You get |
| --- | --- |
| a flag it will let you set | a switch |
| a choice between on and off | a switch, whichever two words it uses |
| a choice, and the values it takes | a select |
| a number with a range | a number |
| words, and how long they may be | a text box |
| a flag it only reports | a binary sensor |
| a door | a door binary sensor, with locked told from merely shut; a fridge has one for each compartment |
| whatever it is complaining about | a binary sensor each |
| the commands it takes | a button each |
| the programmes it will run | a **Programme** select, with **Start programme** and **Stop programme** |
| a programme finishing, or another one-off moment | a **Programme** event, firing `finished`, `aborted`, `preheat_finished` or `alarm_clock_elapsed` |
| how long is left | a duration sensor, and a **Finish at** timestamp |
| anything else it reports | a sensor |

A programme ending is kept in two places on purpose. The binary sensor stays on for as long as the appliance still says so, which is the right shape for a lingering complaint like a door left open. The **Programme** event fires the one instant something happens, which is what an automation triggers on cleanly, rather than having to catch a flag on the turn. It carries whichever of its moments the appliance has: a programme finishing or being cut short, an oven finishing its preheat, a timer going off.

A handful of commands are built like the rest but left switched off until you ask for them: a factory reset, a firmware download or update, the one that switches the appliance's Wi-Fi off, and the lines that open a channel to the manufacturer's support. They are one press and hard to take back, so none sits there pressable out of the box; enable the one you want from the appliance's page. An account set up before this keeps whatever it had, except that these are switched off once on the upgrade.

An appliance that the account lists but that has never once answered raises a
repair notice saying so, because otherwise it arrives as a single Disconnected
sensor and no explanation, which reads like this failing when it is the
appliance not talking to the cloud. The commonest reason is simply that the
appliance is switched off: several kinds, hobs above all, only hold a cloud
connection while they are in use, and one sitting switched off keeps just
enough of its network module awake to answer the app over the local network.
It looks perfectly healthy there while the cloud has never heard from it. The
notice goes away by itself once the appliance answers, and a machine that used
to work and is switched off today raises nothing at all: that is not something
to repair.

Every appliance also gets a **Connection** binary sensor, which is where a
machine going quiet shows up. When the cloud stops calling an appliance
reachable, what it last said stays readable, so a wash can be looked at
afterwards; `binary_sensor.<appliance>_connection` is what says the machine has
gone, rather than every other entity saying it at once. Controls do go
unavailable, since there is nothing to set on an appliance that cannot be
reached.

Beside it is a **Transport** sensor, reading `cloud` or `local`, which says
which way the entry reaches that appliance, so an account set to mixed shows
on each device page which of the two that appliance got. It answers a different question
from the one beside it: the transport is how the appliance would be reached,
the connection is whether it is answering.

The device is named for what the account calls it, with the type code from its
rating plate as the model and the full number with the customer index beside
it.

Reading a description better sometimes moves a key from one kind of entity to
another, and the entity it used to be is taken away when that happens. It
would otherwise sit in the registry for good, unavailable and beyond reach,
beside the one that replaced it.

Four details worth knowing, because they look like faults and are not:

- **The controls are unavailable until remote control is armed** at the
  machine. An appliance whose panel has not been told to accept instructions
  refuses everything, and the app greys the same controls out. Starting needs
  a second permission on top of that, which is why **Start** can be
  unavailable while the rest of the appliance is not.
- **The programme list shrinks and grows.** An appliance that is off, or whose
  door is open, offers nothing; one mid-cycle offers only what it is doing.
  That is the appliance's own rule, and offering anything else earns a
  refusal.
- **The programme decides what can be adjusted.** A cotton wash takes a
  temperature and a spin speed that a wool wash will not, so the options that
  belong to another programme go unavailable rather than disappearing. They
  come back when that programme is chosen again. An option one programme
  lets be set and another only reports is a control all the same, unavailable
  under the programme that only reports it: a hood takes its venting level
  under manual venting alone. Some appliances report
  readings with the programme that its description leaves out: a dishwasher
  over the cloud does it with its energy and water forecasts and the time
  left. Those become sensors all the same, there while the programme reports
  them.
- **A refusal says why.** An appliance that will not do as it is told names the
  reason, and that reason is what appears in Home Assistant rather than a bare
  failure, because it is the only thing that says what to go and do about it.

The **Finish at** timestamp is held still while the estimate is. An appliance
counts down in whole minutes and repeats itself in between, so working the
finishing time out afresh every time it says anything would move it about by a
minute in each direction for the whole of a cycle. It is only moved when the
appliance has changed its mind by more than the counting down explains.

Entity names come from the key rather than from the cloud, because a key is
stable and says what a thing is: `BSH.Common.Status.OperationState` reads as
**Operation state** wherever it turns up. The values are the other way round,
because a key is a poor name for a value and the cloud has a good one:
`LaundryCare.Washer.EnumType.Temperature.GC40` is **40 °C** to the appliance
and would be **GC 40** to anything working it out for itself. Every reading of
an enumerated value also carries the appliance's own word for it as a `value`
attribute, which is what an automation should read: that one does not change
with the language Home Assistant is set to.

## The dashboard cards

An appliance is worth seeing rather than reading down a list, so the
integration ships four dashboard cards, each drawn the way the app draws that
appliance. They come with the integration and are added to the dashboard's own
list of resources for you, so there is nothing to host or register by hand. A
card added while a dashboard is open turns up in the card picker once the page
is reloaded, so reload the browser once after installing or upgrading.

The hob card draws a cooking table: the dark glass surface with each zone
painted on it. Each plate reads its own state and shows it: off, the power
level it is set to, a frying target in degrees with the live pan temperature
beneath it, or an H while it is still warm from an earlier use, with any
countdown alongside. It goes by the appliance's own word for each reading, the
`value` attribute, so it reads a zone the same whatever language Home
Assistant is set to.

    type: custom:homeconnect-hob-card

<p align="center">
  <img src="images/hob-card.png" alt="A four-zone hob as the card draws it" width="480"/>
</p>

The two zones of the flex strip on the left are both set to 3, the round zone
at the back right is off and the one in front of it is at 7.

It is a display rather than a set of controls. A hob only lets itself be driven
while remote control is switched on at the appliance, and it confirms every
change at its own panel, so you are already standing at the hob to set anything
and a card control would save nothing; the card shows what the hob is doing and
leaves the setting to the hob. Tapping a plate opens its reading, its
temperature where it cooks by one and its power level otherwise, so its history
is a tap away. The hob's own panel tells a lot of residual heat from a little
with a capital H and a small h, but the appliance only reports that a plate is
warm and not which, so the card shows a single H.

The dishwasher card lays a dishwasher out the way the app does and drives it
the same way: the programme on a card of its own, the options as pills with an
icon each, the power and the child lock to hand, and a start and a stop. What
the run forecasts for energy and water reads on the same coloured bars the app
uses, beside how long it will take, with a warning across the top while the
door is open. Every control is the appliance's own entity, so whatever the
card does the appliance does. An option belongs to the programme that offers
it, so a pill greys out while a programme that has never heard of it is
selected rather than sitting there doing nothing.

Once a programme is under way the card says so: what the appliance reports
it is doing, how far along it is on a bar, and when it should be done in the
time format and time zone your profile asks for, while the duration counts
down what is left. The start button says the same in place of Start, and
becomes a pause or a resume where the dishwasher offers them. The programme
and its options stay locked until the dishwasher no longer reports the run
as finished, all but Silent, which quietens a wash already under way.

    type: custom:homeconnect-dishwasher-card

<p align="center">
  <img src="images/dishwasher-card.png" alt="A dishwasher as the card draws it" width="320"/>
</p>

Eco 50 is the programme here, its energy and water forecast on the bars beside
how long the run takes, and the door is still open, so the warning sits across
the top.

The appliance card is the same idea for every other programme machine: a
washer, a dryer, a washer-dryer, an oven, a microwave, a coffee maker or a
wine cooler. It reads whatever the machine offers rather than a list held per
model, and draws it the way the app does: the programme on its own card, the
forecast on coloured bars, and the options each by what it is, a flag as a
chip, a choice as a picker, a number as a slider, with the power, the child
lock and a start and a stop. An option the current programme doesn't take, or
any option while no programme is set, is greyed out. It is built the way the app builds these, from the
machine's own parts, so it fits one it has never seen. The hob and the
dishwasher keep their own cards, drawn to their own shapes.

    type: custom:homeconnect-appliance-card

The cooling card is for the machines that hold a temperature rather than run a
programme: a fridge, a freezer, a fridge-freezer. They have no programme and no
start, so it draws what they do have, a temperature to set for each compartment
as a stepper and the modes they offer, super and eco and holiday and the child
lock, as switches, with the door warning across the top while a door is open,
naming the compartment: "Please close the freezer door." A temperature that is
unavailable while another is not, such as one in the unit the fridge is not set
to, is left out.

    type: custom:homeconnect-cooling-card

Add any of them from the dashboard's card picker, where a small form lets you
choose the appliance and give the card a heading; with only one of that kind on the
system it is chosen for you and even that is not needed. Where there is more
than one, set which:

    type: custom:homeconnect-dishwasher-card
    device: <the dishwasher's device id>
    name: Kitchen dishwasher

A dashboard whose resources are kept in YAML rather than in storage has no such
list to add to, so there the one resource line is added by hand.

One honest limit on the hob card. The picture is drawn, not photographed:
there is no cooktop image to be had, from the app or anywhere, so this is a
rendering rather than a likeness of your exact model. Where the zones sit is
not made up, though. A hob describes the position, size and shape of each of
its zones, and it is drawn in that arrangement, a flex strip down one side and
round zones on the other laid out as they really are. Reached directly, the
description is already kept. Over the cloud it is fetched from the account the
first time a hob card is opened, and kept until the entry is reloaded or Home
Assistant restarts, since the cloud readings give no place for a joined flex
zone. Should that fetch fail, the zones fall back to a tidy grid until the
card is next opened. Each card reads the same entities any appliance of its
kind exposes, so it works without knowing which model it is looking at. The
programme picker and the start and stop buttons are found by their translation
key rather than their entity id, since Home Assistant builds a new entity's id
in its own language: `select.lavastoviglie_programma` on an Italian system.

A hob that can join two of its zones into one is drawn as it stands: the joined
zone shows only while the two are joined, and the two on their own the rest of
the time, since the hob marks whichever are not in use as not selectable.

## Cloud or local

An appliance answers on the network it is already on, and will do it with no
cloud involved. **Reconfigure** the entry to move it between the two; nothing
else changes and there is no need to sign in again.

There are three choices. Through the cloud reaches every appliance that way.
Straight to the appliances reaches every one directly, and never sends one
through the cloud: one that can't be learnt stays unavailable with a repair
saying why, and the others work as usual. Straight to the appliances where
possible reaches directly the ones that have been learnt and found on the
network, or given an address, and the rest through the cloud, so an appliance
with no key for local control, or one Home Assistant can't see on the network,
keeps working. That last one is what a new account starts on. An appliance on
the cloud that turns up on the network is taken over by the integration setting
itself up again, so no appliance is ever fed both ways at once. Otherwise which
way each appliance went is settled when the entry sets up, not by whether it
happens to be answering: one reached directly that drops off the network stays
unavailable rather than switching over. Mixed runs the cloud's event stream for
the appliances on the cloud and ignores what it says about the others.

An appliance that can be reached directly but misbehaves there can be kept on
the cloud while the others stay local: the entry's **Configure** lists the
account's appliances, and the ones ticked go through the cloud whether they
are found on the network or not. Saving it loads the integration again. Only
mixed has this, since local never sends an appliance through the cloud.

The same **Configure** takes an address for each appliance, for one whose
announcement never reaches Home Assistant, as when it is on another VLAN. Give
an IP address or a host name, with no port: Home Assistant has to be able to
reach it there on port 443, or 80 for the older sort. The address is used
instead of whatever the appliance announces, so one that changes is best given
as a host name or a fixed lease. Set to mixed, an appliance given one is
reached directly and no longer through the cloud, unless it is also ticked to
stay there, and with a wrong address it is unavailable until that is corrected.
Only the way the address is written is checked when it is saved. Emptying the
field goes back to looking for the appliance. An address does not replace the
key, so an appliance the account has none for still can't be reached directly.

Signing in is needed either way, and once either way. The account is the only
place two things are kept, and neither is on the network: the key an appliance
is reached with, and the appliance's own description of itself. Both are
fetched once and kept between restarts, so nothing about what an appliance is
doing is asked of the cloud again. Only the description is read once more,
after an update that makes use of more of it. The account listing is still
read every half hour, to notice an appliance being paired, renamed or
unpaired; that is the whole of what the cloud is asked once an appliance is
reached directly.

|  | Through the cloud | Straight to the appliance |
| --- | --- | --- |
| works away from home | yes | no |
| works with the internet down | no | yes |
| counts against the API quota | yes | no, after the first look |
| how changes arrive | one stream for the account | each appliance's own connection |
| finds the appliance by | the account | its own announcement on the network, or the address you give |
| needs a key from the account | no | yes, one per appliance |

Unless it is given an address, local control needs each appliance to be on
the same network as Home Assistant and announcing itself on it, which is what
the discovery card is built on. An appliance that cannot be found that way
stays unavailable until it turns up, and one that turns up on a different
address, as it does when its lease changes, is followed there.

It also needs the account to publish a key for that appliance. Each key
stands under the appliance it belongs to rather than in the account's list of
what is paired with it, and it is asked for one appliance at a time. Keys and
descriptions are kept on the disk after that, and deleted when the account is
removed from Home Assistant. An account removed with 2026.12.7 or older left
them in the `.storage` folder, in files named `homeconnect.<id>.local` and
`homeconnect.<id>.models`. An appliance whose key or description can't be
had, or whose key doesn't read, is the only one affected: it stays
unavailable, with a repair under Settings saying which one and why, and every
other appliance is reached as usual. Reloading the integration tries again,
and the repair goes once it works. The account service exists once for
Europe and once for North America, and the one the cloud says the account
belongs to is asked first. The other region turning the token down only means
it has never heard of the account, so that alone never stops the rest. Why
setting up failed is shown in Home Assistant's own language, with the
technical detail inside it left in English.

The entities are the same either way, and so are their names and their unique
ids, because both sides are turned into the same shapes before anything above
them sees them. Moving an entry between the two keeps every entity and all of
its history.

A few differences worth knowing. Talked to directly, an appliance says
everything in numbers, and the words come from its description file rather
than from the cloud, so a value reads as its key rather than in the language
Home Assistant is set to. The units are the same either way, because a
description says what each thing is as well as how large it may be; and where
a programme puts its own tighter limits on an option it shares, those are read
from the description too, so a number stops where the chosen programme stops
rather than at the widest the appliance could ever allow. A description may
also narrow a list of choices itself, as a hood does to make its power state
off and on only; the names come from the full list, so the power state is a
switch there. The network interface stays a reading even where the
description lets it be written, since switching the Wi-Fi off from here would
leave no way back to the appliance. And stopping a
programme is the appliance's own stop command rather than emptying
the programme slot, which comes to the same thing but is only offered by an
appliance that describes that command.

The description file is not the last word on what an appliance offers. A
washer or dryer writes every one of its programmes there as unavailable and
turns on the ones it offers once it is talked to, and it marks some commands,
pause and resume among them, as ones it will not take. What the appliance says
on top of the file about its programmes and commands is read as it says it,
so the programmes, the options that come with each, and the command buttons
follow what it will take at the moment. A command it is not taking shows as
unavailable rather than failing when pressed, and that includes the stop
button, since stopping is the stop command: the hob tried here (EX651HEC1E)
keeps it locked even while it is running, so there the programme is stopped
at the hob itself. Settings and
options keep what the file says, since whether one can be written decides
which entity it is. A setting the appliance locks for the moment, as the hob
does with two of its own once connected, stays the same entity and is
unavailable until it is unlocked. So is one the appliance turns off for the
moment: a fridge keeps a setpoint in Celsius and another in Fahrenheit for each
compartment, and only those of the unit it is set to are available. Where the
appliance gives a setting another range than the file does, its own is used:
the same fridge takes its freezer down to -22 °C, and its file says -21. The
power state is the one setting offered to set even where the file writes it
read-only, as some washers and ovens do while taking standby all the same: it
is available while the appliance says it will take it. Over the cloud a power
state described that way stays a reading.

A programme is not a value. An appliance keeps one programme it is running
and one it is set to run, and reports which by number along with everything
else it holds, but each of the two is a slot of its own that takes only the
programme and the options it is to run with, together. Sending the same
number the other way, as though the slot were one more thing to set, is
acknowledged and then quietly ignored: the appliance carries on with the
programme it already had while everything here shows the one that was asked
for. So a programme goes on its slot, and what was held back for the start
goes with it in the same breath rather than one option at a time. Where the
description marks a slot `fullOptionSet`, as an oven does, every option the
programme is set to run with goes along too, on choosing it as well as on
starting it: such an oven acknowledges a start without them and stays ready,
and has been reported to refuse the choice with a 526. A slot that also says
`validate="false"`, as a hob's does, is set to the programme alone. A
description kept by 2026.12.6 or older does not have that word, so it is read
from the account once more, and until it has been the programme is chosen
alone. A hood describes its selected slot as read only and refuses a programme
put there, so on a hood described that way choosing a programme starts it, the
way the app does. A programme other than the one the hood is on starts with
its options at the values the description gives it, since what the hood
reports still belongs to the last programme.
A hood also acknowledges an option written on its own and keeps running as it
was, so changing one while a programme runs starts that programme again with
the new value, as the app does. Setting the venting level to a stage turns the
intensive level off and the other way round, where the programme lets the
other one be set to off; turning one off leaves the other as it is.

The Wi-Fi signal strength reading is left switched off for an appliance
reached directly: it reports only zero for it rather than a real figure, so
switch it on from the appliance's page if its own reading is wanted.

## Reporting a problem

The device page offers to download diagnostics, and that is the one to send:
it carries the whole of what that appliance said about itself, what it can do,
what it is doing, whether it is reached through the cloud or directly, how
often the account is being asked, and the appliance's own description file as
the cloud sent it. That last one matters more than it
sounds: what the rest of the report shows is what this integration made of
the description, and only the description itself says whether something
missing was never there or was dropped on the way in. The integration
entry offers the same thing for every appliance on the account at once, which
is worth having only when the trouble is with the account rather than with a
machine.

Both are redacted the same way the logs are, so tokens and the serial number
that names one particular machine are replaced by a note of their length. The
brand, the model and everything the appliance said about itself stay readable.
Home Assistant adds the integration's repairs to the download as they are, so
a repair is filed under a digest of the appliance id rather than the id itself.

For a model this has never seen, that download is the one thing a report cannot
do without.

When a control does not take, the log is the other half. An appliance reached
directly can refuse a write, and says so with a number and nothing else. The
control goes back to what it showed before, the action that asked for it fails
with that number, and what was refused is written out beside it in the log. One
that says nothing within five seconds, or whose connection drops first, fails
the same way, since nobody knows whether it was taken. Where it was, the
appliance reports the new value and the control shows it. A lamp still goes on
where only its colour or brightness was refused.

    WARNING ... 192.0.2.4 refused to set 0x1401 to True: 400

That is a warning rather than a debug line, since a refused write is the whole
of why the thing that was asked for did not happen. Turn debug on for
`custom_components.homeconnect` and the write that was refused is there too,
naming the key as well as the number, along with a line whenever the appliance
changes which programme it is set to or running. Between them they say whether
an appliance turned something down or took it and then went its own way.

## When the controls go unavailable

An appliance that is not being heard from cannot be set to anything, so every
control on it goes unavailable. Readings stay, holding whatever it last said.
The **Connection** binary sensor says which it is, and the **Transport** sensor
beside it says which way it was being reached.

Through the cloud, an appliance talks to Home Connect itself rather than
through Home Assistant, so one that has dropped off its own network looks
exactly like this while the integration carries on talking to the cloud quite
happily. Check the connection sensor first, and the appliance's own network
settings after that.

Reached directly, the appliance has to be on the same network and to have
announced itself on it at some point, since that is how its address is learnt,
or to have been given the right address under **Configure**. Being switched off
does not stop it answering: a hob that is off still holds a connection and
reports everything, and says the moment it is switched on.

**An appliance allows one direct connection per identity.** A client says who
it is when it connects, and a second client saying the same thing is let in
while the first is closed, so the two take the appliance off each other every
few seconds for as long as both keep trying. Different identities sit side by
side without trouble. This integration says `homeassistant` followed by a few
bytes of this install's own id, so the Home Connect app (which says its own
thing) and even a second Home Assistant on the same network each reach the
appliance without disturbing the others. The only way to collide is to make
something announce the same name on purpose.

If every control is unavailable and the connection sensor says the appliance is
there, remote control has not been armed at the machine.

## How the login works

The app is an ordinary OAuth 2 public client with PKCE, and this is the same
exchange with one manual step in the middle of it.

1. `GET /security/oauth/authorize` on `api.home-connect.com`, with the app's
   client id, one of its two registered redirect addresses, its scopes,
   `prompt=login` and the digest of a secret generated a moment earlier. The
   cloud sends whoever is walking it on to SingleKey ID, which is where the
   account is actually signed in to.
2. SingleKey ID takes the address and then the password, each on its own page,
   and hands the account back through `api.home-connect.com` to the registered
   address, with a one time code on it.
3. `POST /security/oauth/token` trades the code, the secret and the client id
   for an access token and a refresh token. There is no client secret: a
   public client has none, which is the whole reason PKCE exists.

The app registers two addresses to be sent back to and only one is any use
here. The other, `hcauth://auth/prod`, is a private scheme only a phone can
open: a browser will not, and the hop that fails leaves the address bar on the
last page that did load, with the code nowhere. Nor can the sign in be walked
without a browser to get round that, which is what the captcha in step 2 is
there to stop.

A renewal hands back a whole pair. The refresh token in it has so far been the
same one every time, but Home Connect can also give out a new one with each
renewal, so every pair is reported through a listener and written back to the
entry. Renewing a token that was issued moments earlier is refused with a 429,
which is not a failure while the token in hand still works, so it is kept.

The credentials in `const.py` are the production values shipped in the Home
Connect Android package. They identify the app rather than the user, are the
same for every installation, and are not secrets: an appliance answers only to
a client its account has been paired with, and the app's client is the one
every account already trusts. That is what makes an ordinary login enough.

## What it talks to

Signing in and reading the account happen on `https://api.home-connect.com`.
Both the OAuth endpoints and the appliance API live there, and both regions
the app knows about share the one host, so there is nothing to ask about.

Set to reach the appliances through the cloud, that host is the whole of it:

| | |
| --- | --- |
| `GET /api/homeappliances` | what is on the account |
| `GET /api/homeappliances/{id}/status` | what it reports about itself |
| `GET /api/homeappliances/{id}/settings` | what it has, then one call each for what they take |
| `GET /api/homeappliances/{id}/commands` | what it can be told to do, asked again as it runs or pauses until it has named pause and resume, and at each start and change of operation state while it has named none |
| `GET /api/homeappliances/{id}/events` | what it is complaining about now |
| `GET /api/homeappliances/{id}/programs/available` | what it will run, and one call for what each takes |
| `GET/PUT /api/homeappliances/{id}/programs/{active,selected}` | what it is doing, and what it is set to |
| `DELETE /api/homeappliances/{id}/programs/active` | stop what it is doing |
| `PUT /api/homeappliances/{id}/settings/{key}` | change a setting |
| `PUT /api/homeappliances/{id}/programs/{slot}/options/{key}` | change an option |
| `PUT /api/homeappliances/{id}/commands/{key}` | send a command |
| `GET /api/homeappliances/events` | the stream, carrying the whole account |

Set to reach the appliances directly, it asks the account's own service two
things about each appliance once, the second of them again after an update
that makes use of more of it. Otherwise the only thing it reads from the cloud
is the appliance listing above, every half hour, to catch a pairing or a
rename:

| | |
| --- | --- |
| `GET /api/appliance/v2/appliances/{id}/encryption-information` | the key that appliance is reached with |
| `GET /api/iddf/v1/iddf/{id}` | that appliance's own description of itself |

Those live on `eu.services.home-connect.com` or `na.services.home-connect.com`
depending on the account, which nothing says in advance, so each is tried
until one answers and the one that did is remembered.

A description also names a third address, the table saying what the number on
each described thing means. That one is not fetched: it has sat unchanged
since 2014 and is generated into `content.py` by `tools/make_content_types.py`,
because naming a unit should not need a schema host to be reachable.

The appliance itself answers on a websocket at `/homeconnect`. Newer ones
secure the connection with that shared key instead of a certificate, on port
443; older ones speak plain websocket on port 80 and encrypt each message
themselves, chaining the cipher and a running digest so that a replayed or
reordered message is refused. Both are spoken here, and neither needs a
dependency: shared key TLS has been in the Python standard library since 3.13
and Home Assistant already ships the rest. Neither is sent an `Origin` header:
the app sends none, and ovens are reported to refuse a blank one with a 403.

Reading one appliance in full costs a call for every setting it has, which is
the most expensive thing here and the reason the answers are kept between
restarts. They describe the model rather than what it is doing, so two
appliances of the same model ask once between them, and a restart asks not at
all.

Starting a programme through the cloud costs two calls more than the start
itself. A start is reported to take nothing over from the selected programme:
what it does not name runs at the defaults, and naming an option the programme
does not take at the moment gets the whole start refused. So what the
programme is set to and what it takes are both asked for first, and the start
names what is in both. Where either can't be had, or the appliance turns out to
be set to another programme, nothing is started and the action fails. A
favourite the cloud describes nothing of is started without naming any. A
delay set at the appliance itself is not passed on, only one set here.

## Branding

`custom_components/homeconnect/brand/` holds the two PNGs Home Assistant looks
for when an integration is not listed in home-assistant/brands. Both are the
Home Connect application icon scaled, and `tools/make_icons.py` regenerates
them from it; it needs Pillow, which Home Assistant already ships. There is no
logo pair, a logo being a wordmark and the application icon being a square
mark.

The Home Connect name and mark belong to BSH Hausgeräte. They are here to
identify the appliances this integration talks to, the same way every other
manufacturer logo appears in home-assistant/brands.

## Development

    make check

runs the four the CI workflow runs, and nothing the workflow does not, so a
local pass is the same set of checks a push faces:

    ruff check .
    ruff format --check .
    mypy custom_components/ tests/ tools/
    pytest tests/

`make check` prefers a virtualenv under `tmp/venv` when there is one, so the
checks run against the pinned versions rather than whatever is on the path.

Everything imported at runtime ships with Home Assistant: `aiohttp`,
`cryptography`, `zeroconf` and `voluptuous`, so the manifest lists no
requirements of its own. The checks need `homeassistant` and
`pytest-homeassistant-custom-component`.
Neither is needed to run the integration. The decompiled app and the scratch
work live in `tmp/`, which is not tracked, as is the app package itself.

`tools/check_login.py` walks the whole sign in against a real account outside
Home Assistant, says which step fails, and logs every request and answer
redacted. `--dump DIR` writes what every appliance said into that directory
with the serial numbers taken out, which is what a fixture is made from.

`tools/talk_to.py` holds a conversation with one appliance over the local
network, using the integration's own link, and prints every frame, every
value and every change of connection as they happen. It only listens: nothing
in it writes to the appliance. The shared key is read from a file so that it
lands in neither the shell history nor the process list, and that file belongs
under `tmp/`, which is not tracked. It announces a different identity from the
integration, so the two listen to one appliance at once without taking it off
each other; `--device-id` with the integration's own name, `homeassistant-`
and the last four characters of this install's id, makes it stand in the
integration's place instead, for seeing what a collision looks like.

The tests load a washing machine and an oven and check what comes out of them.
The config flow tests drive the real Home Assistant flow machinery, so they
cover which step follows which, what lands in the config entry, and which
message a failure puts on the form. Nothing in them touches the network.

**Validate** runs HACS validation and hassfest on every push, on any branch.
**Tests** runs the lint, the type check and the suite, but only on `main` and
on pull requests, so a push to a branch with no pull request open runs
Validate alone and a green tick there is not the whole set of checks.

Neither HACS validation nor hassfest runs locally. hassfest reads a good deal
more than the manifest: the strings and the translations are held to rules of
its own, so that workflow is the first sign of anything it covers.

A third, **Autorelease**, runs only when the version in the manifest changes.
It holds the release back on the same three checks, then tags the commit,
writes the release with the notes running from the tag before it, and puts a
zip of `custom_components/homeconnect` on it. Releasing is therefore a matter
of bumping the version and pushing. A release written by hand before the
workflow gets there keeps its own notes and is only given the zip, which is
how a release worth writing up properly still gets one.
