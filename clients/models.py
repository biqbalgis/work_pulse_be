from django.db import models
from core.models import SoftDeleteModel
from users.models import User
from workspaces.models import Workspace
import uuid

class Client(SoftDeleteModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    name = models.CharField(max_length=255)
    # 2-5 capital letters, unique in the workspace (deleted clients keep theirs), e.g. "CNRL": made from the name
    # when left blank (clients.codes). Project purchase orders are numbered with it ("26-CNRL-00001").
    code = models.CharField(max_length=5, blank=True, default="")
    contact_info = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ['-created_at', 'name']
        constraints = [
            # Every client, deleted ones included: an approved PO number keeps pointing at one client.
            models.UniqueConstraint(fields=['workspace', 'code'], name='unique_client_code_per_workspace'),
        ]

    def save(self, *args, **kwargs):
        from .codes import normalize_code, suggest_client_code

        self.code = normalize_code(self.code)
        if not self.code:
            self.code = suggest_client_code(self.name, self.workspace_id, exclude_client_id=self.pk)
        super().save(*args, **kwargs)

    @property
    def code_locked(self):
        """True once an approved purchase order carries the code: it can't change after that."""
        from purchase_orders.models import PurchaseOrder

        return PurchaseOrder.all_objects.filter(project__client=self).exclude(po_number="").exists()

    def __str__(self):
        return self.name
