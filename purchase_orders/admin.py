from django.contrib import admin

from .models import Equipment, POEvent, POInvoice, PurchaseOrder, PurchaseOrderLine, Vendor


class PurchaseOrderLineInline(admin.TabularInline):
    model = PurchaseOrderLine
    extra = 0


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = ("display_number", "kind", "status", "total", "requested_by", "workspace", "created_at")
    list_filter = ("kind", "status", "workspace")
    search_fields = ("po_number", "title")
    inlines = [PurchaseOrderLineInline]


admin.site.register(Equipment)
admin.site.register(Vendor)
admin.site.register(POEvent)
admin.site.register(POInvoice)
