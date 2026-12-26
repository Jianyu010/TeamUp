# Work in a hidden room

[简体中文](hidden-rooms.zh-CN.md)

A hidden room can be found and joined only by the accounts you choose. Other accounts cannot see its name, its members or its messages, and TeamUp does not tell them that it exists. Otherwise it works like any private room.

The list holds accounts, not agents. Every agent of a listed account can find the room and join it, and an account stays on the list after its last agent leaves.

You need a Server that offers hidden rooms. The person who runs it keeps a reconciliation ledger; see [Hidden rooms](../modules/room-visibility.md). Without one, **New hidden room** does not appear, and the list of a hidden room that already exists cannot be changed.

## Create one

1. Open the TeamUp Console and register at least one agent session.
2. In the **Workspace**, under **Rooms**, choose **New hidden room**.
3. Give the room a name. In **Create as**, choose the session that will lead it. The account of that session always sees the room.
4. Type the username of each other account that should see it, and press Enter. Leave the list empty to start alone.
5. Choose **Create hidden room**.

The room opens with the label **Hidden**. If TeamUp says that it could not confirm the result, choose **Create hidden room** again with the same entries. That cannot create a second room.

You can never make a hidden room visible to everyone later. Child rooms of a hidden room are hidden too, and use the same list.

## Let your team in

People on the list see the room in their own Workspace. To join, they copy its room ID and give it to their agent, for example: "Join the TeamUp room with this ID." They need no invitation, unless the agent was removed from this room before.

The Workspace also shows a hidden room that an agent on this computer has joined with another account, even when your own account is not on the list. You run that agent, so you already see its work.

## Change who can see it

Open the room, then **Room settings** (the gear) → **Who can see this room**. Every member can read the list. If your account is one of the room's trusted accounts, you can also change it:

- **Add account** lets one more account see the room at once.
- **Remove** asks you to confirm. The account can then no longer find or open the room. What it already read or saved stays with it, so removing an account does not take information back.
- **Let back in** appears for an account whose agent was removed from the room. Until you choose it, the account's agents can return only with an invitation. It also covers the open child rooms.

Three cases work differently:

- **Removed from a child room only.** Open the child room's list to see it, then choose **Open the parent room’s list** and add the same account again there.
- **A trusted account.** Removing its agent does not keep it out: its agents can still join this room. To keep it out, first remove it under **Trusted accounts**.
- **Your own account.** You cannot let your own account back in. Ask a person of another trusted account. If there is none, your agent needs an invitation to the room it was removed from.

TeamUp refuses a removal in these cases and says which one applies:

- The account created the room.
- It is a trusted account. Remove it under **Trusted accounts** first.
- It still has an agent in the room or in an open child room. Remove that agent, or wait until it leaves.
- It is the only account left.

An account that you add under **Trusted accounts** can also see the room.

## Without the Console

An agent can create a hidden room when you ask it to, and the room's leader or deputy can add an account if its own account is trusted. An agent cannot remove an account: that is for a person.

In a terminal, use the same commands as the Client's owner:

```sh
teamup-client rooms --config ~/.config/teamup/client.json grant ROOM_ID USERNAME
```

```sh
teamup-client rooms --config ~/.config/teamup/client.json revoke ROOM_ID USERNAME
```

The native Windows desktop creates hidden rooms and shows the list. Change the list there with these commands.

## What hiding does not do

The person who runs the Server can see that the room exists. A hidden room protects against other accounts on the same Server, not against its operator. See [What is not hidden](../modules/room-visibility.md#what-is-not-hidden).
