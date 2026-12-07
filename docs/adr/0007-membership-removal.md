# 0007. Remove memberships without deleting accounts or content

## Status
Accepted

## Context
Adding users to groups and adding users or groups to spaces lacked a reverse
operation. Administrators need to correct membership and revoke grants without
deactivating workspace accounts or deleting objects. This extends the access
management surface, not the permanent-deletion policy in ADR 0004.

Observed HTTP requests on isolated Docmost CE 0.80.1 and 0.98.1 show that group
and space membership removal each accepts one target per request. Space removal
rejects the last administrator entry, but removing the last member of an admin
group can leave an empty group as the only administrator of a space.

## Decision
- Add `remove_group_members` and `remove_space_members`, both under `admin`
  scope, using the caller's Docmost session and destructive MCP annotations.
- Use existing human confirmation, including the existing fallback for clients
  without elicitation. A decline or failed supported elicitation performs no writes.
- Read all membership pages with bounded, fail-closed pagination. Resolve group
  names unambiguously and deduplicate targets before any mutation.
- Refuse the default group and removals leaving a group without an active member.
  This applies to every group because a group may administer an inaccessible space.
- Refuse group membership removal when `ALLOWED_SPACES` is set: group membership
  is global and cannot be confined to that list. Space removal honors the list.
- Before space removal, require a remaining active user administrator, directly
  or through a populated administrator group. Read workspace activation state.
- Recheck after confirmation. Serialize both removal tools with a shared lock
  in this server instance. External clients, other processes and role changes
  outside these two tools are not part of this lock; these checks are not an
  atomic or distributed guarantee against concurrent access changes.
- Verify each removal by reading membership again. Process sequentially and
  stop at an unconfirmed outcome, preserving explicit results for previous and
  unattempted targets. Never claim rollback, full access revocation or success
  after a timeout solely from an HTTP success response.

## Consequences
Accounts, groups and content remain. Direct space removal may leave inherited
access, and group removal may leave direct membership or other group grants.
Clearing every member of an otherwise harmless group is intentionally refused;
this conservative restriction avoids emptying a possible administrator group.
No database migration, new configuration or renamed existing tool is required.
