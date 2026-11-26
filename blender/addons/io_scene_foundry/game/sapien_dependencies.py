"""Ordering decisions for jointly authored streaming namespaces."""


def zones_first(designers,zones,current=None):
    if designers is None or zones is None:return False
    old,new=(current or designers.before).rows,designers.after.rows
    retired={i for i,row in enumerate(old) if not row.deleted and (i>=len(new) or new[i].deleted)}
    # Clear live zone-set masks before retiring those designer slots. Creation
    # takes the opposite order: publish the designer catalog, then its users.
    if retired:
        added=sum(1<<i for i,row in enumerate(new) if not row.deleted and (i>=len(old) or old[i].deleted))
        if any((r.required|r.forbidden)&added for r in zones.after.sets):
            from .sapien_objective_tree import PendingEdit
            raise PendingEdit('Clear retired designer-zone memberships before assigning newly created zones in the same live edit.')
    return bool(retired)
