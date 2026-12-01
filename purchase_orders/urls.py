from django.urls import path
from rest_framework.routers import SimpleRouter

from .views import EquipmentViewSet, PODocumentDownloadView, PurchaseOrderViewSet, VendorViewSet

router = SimpleRouter()
# Equipment and vendors first: their paths sit under purchase-orders/ too.
router.register(r"purchase-orders/equipment", EquipmentViewSet, basename="po-equipment")
router.register(r"purchase-orders/vendors", VendorViewSet, basename="po-vendors")
router.register(r"purchase-orders", PurchaseOrderViewSet, basename="purchase-orders")

urlpatterns = router.urls + [
    path("po-documents/<uuid:pk>/download/", PODocumentDownloadView.as_view(), name="po-document-download"),
]
