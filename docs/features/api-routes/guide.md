# API Routes Generator - User Guide

This guide shows you how to use the API Routes Generator effectively with practical examples and common patterns.

## Customizing Generated Routes

You can control which endpoints are generated and customize their behavior:

### Selective Endpoint Generation

```python
from fastedgy.api_route_model import api_route_model


# Enable only list and get endpoints
@api_route_model(list=True, get=True, create=False, patch=False, delete=False)
class ReadOnlyProduct(Model):
    name = fields.CharField(max_length=200)
    price = fields.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        tablename = "readonly_products"


# Custom endpoint configuration
@api_route_model(
    list=True,
    get=True,
    create={"status_code": 201, "summary": "Create a new product"},
    patch={"summary": "Update product details"},
    delete=False,  # Disable delete endpoint
)
class Product(Model):
    name = fields.CharField(max_length=200)
    description = fields.TextField()
    price = fields.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        tablename = "products"
```

## Built-in Features

Generated endpoints automatically integrate with FastEdgy's advanced features:

- **[Pagination](../pagination/overview.md)** - Standard limit/offset pagination with metadata
- **[Ordering](../ordering/overview.md)** - Sort by any field including nested relations
- **[Query Builder](../query-builder/overview.md)** - Advanced filtering with X-Filter header
- **[Fields Selector](../fields-selector/overview.md)** - Control response fields with X-Fields header

```bash
# Example combining all features
GET /api/products/?limit=25&order_by=category.name,price:desc
X-Filter: ["&", [["is_active", "=", true], ["price", ">=", 100]]]
X-Fields: name,price,category.name,description
```

## Working with Relationships

### ForeignKey relationships

A foreign key points to a single related record. The same field accepts several input forms,
including the same operations as collections applied to one record.

#### Simple mode

For the common cases, set the field to an id, an object or `null`:

```bash
# Link by id
POST /api/products/
{"name": "Smartphone", "category": 1, "price": "599.99"}

# Link by object (id only)
POST /api/products/
{"name": "Smartphone", "category": {"id": 1}, "price": "599.99"}

# Link and update the related record (id plus other properties)
POST /api/products/
{"name": "Smartphone", "category": {"id": 1, "name": "Phones"}, "price": "599.99"}

# Unlink (nullable foreign keys only)
PATCH /api/products/42
{"category": null}
```

A foreign key declared with a `lookup` also links by a string, matched on a field of the target
(see [Foreign Key](../orm-extensions/fields.md#foreign-key)):

```bash
# Link by lookup, with `category = fields.ForeignKey("Category", lookup="name")`
POST /api/products/
{"name": "Smartphone", "category": "Phones", "price": "599.99"}
```

#### Advanced mode

For the remaining cases, use a single operation `[action, value]` (the same actions as
collections, applied to one record):

**Available operations:**

| Operation | Description | Example Value |
|-----------|-------------|---------------|
| `link` | Link an existing record | `["link", 42]` |
| `unlink` | Remove the link (keep record) | `["unlink"]` |
| `create` | Create a new record and link it | `["create", {"name": "New"}]` |
| `update` | Update the record and link it | `["update", {"id": 10, "name": "Updated"}]` |
| `delete` | Delete the record and remove the link | `["delete", 15]` |

**When to use each form:**

- **id / `["link", id]`** - Link an existing record
- **object `{"id": ...}`** - Link an existing record (object form)
- **object `{"id": ..., ...}` / `["update", {...}]`** - Link a record and update its properties
- **`null` / `["unlink"]`** - Remove the link without deleting the record (nullable foreign keys only)
- **`["create", {...}]`** - Create a record and link it in a single request
- **`["delete", id]`** - Permanently delete the record the foreign key holds and remove the link

**Examples:**

```bash
# Create a related record and link it in a single request
POST /api/products/
{"name": "Smartphone", "category": ["create", {"name": "Phones"}], "price": "599.99"}

# Update the linked record and ensure the link
PATCH /api/products/42
{"category": ["update", {"id": 1, "name": "Renamed"}]}

# Delete the linked record and clear the foreign key
PATCH /api/products/42
{"category": ["delete", 1]}
```

!!! note "Required foreign keys"
    A required (non-nullable) foreign key cannot be unlinked: `null` and `["unlink"]` are rejected.

`["delete", id]` takes the record the foreign key holds: any other id is rejected (400), and a creation has
none to delete.

The values of a nested `create` or `update`, on a foreign key as on a collection, take the fields the related
model's own create or patch body takes: a field the API does not write directly (`exclude`, `read_only`, the
workspace key) is ignored there too.

Foreign keys can be filtered by related fields too:

```bash
GET /api/products/
X-Filter: ["category.name", "=", "Electronics"]

GET /api/products/
X-Filter: ["category", "=", 1]
```

### ManyToMany & OneToMany relationships

FastEdgy provides two modes for managing collections of related records.

#### Simple mode

For small sets or complete replacements, use a simple list of IDs:

```bash
# Create with related items
POST /api/products/
{
  "name": "Laptop",
  "tags": [1, 2, 3]
}

# Replace all relations
PATCH /api/products/42
{
  "tags": [4, 5, 6]
}
```

The simple mode automatically executes a `set` operation that replaces all existing relations.

A relation declared with a `lookup` (many to many) or a `related_lookup` (the reverse of a
foreign key) also names its records by that key, in both modes:

```bash
# With `tags = fields.ManyToMany("Tag", related_name="products", lookup="name")`
PATCH /api/products/42
{"tags": ["Sale", 7]}

PATCH /api/products/42
{"tags": [["link", "New"], ["unlink", "Sale"]]}
```

#### Advanced mode

For large collections or partial updates, use granular operations to avoid performance issues:

!!! info "Performance optimization"
    When a product has 1000 linked tags and you want to add just one more, simple mode would require sending 1001 IDs and the server would unlink 1000 relations then re-link 1001. Advanced mode lets you send just `["link", 1001]` for optimal performance.

**Available operations:**

| Operation | Description | Example Value |
|-----------|-------------|---------------|
| `link` | Add relation to existing record | `["link", 42]` |
| `unlink` | Remove relation (keep record) | `["unlink", 23]` |
| `create` | Create new record and link it | `["create", {"name": "New"}]` |
| `update` | Update record and ensure link | `["update", {"id": 10, "name": "Updated"}]` |
| `delete` | Delete record and remove relation | `["delete", 15]` |
| `set` | Replace all relations | `["set", [1, 2, 3]]` |
| `clear` | Remove all relations | `["clear"]` |

**When to use each operation:**

- **`link`** - Add one item to a large existing collection without touching others
- **`unlink`** - Remove one item from a large collection
- **`set`** - Reset the entire collection (same as simple mode)
- **`clear`** - Revoke all access or empty the collection
- **`create`** - Create and link in a single operation
- **`update`** - Modify a linked record and ensure the link exists
- **`delete`** - Permanently remove a linked record

`unlink` and `delete` act on a record the relation holds: any other id is rejected (400). A one-to-many child is
deleted as it is, even when its foreign key is required; a many-to-many link is removed with it.

**Examples:**

```bash
# Add one item to existing large collection
PATCH /api/products/42
{
  "tags": [["link", 1001]]
}

# Multiple targeted modifications
PATCH /api/products/42
{
  "tags": [
    ["link", 50],
    ["unlink", 23],
    ["update", {"id": 10, "name": "Updated Name"}]
  ]
}

# Create and link in one request
POST /api/products/
{
  "name": "Gaming Laptop",
  "tags": [
    ["link", 1],
    ["create", {"name": "Limited Edition"}]
  ]
}

# Complete reset (equivalent to simple mode)
PATCH /api/products/42
{
  "tags": [["set", [1, 2, 3]]]
}

# Clear all relations
PATCH /api/products/42
{
  "tags": [["clear"]]
}
```

**Operation order:**

Operations are executed sequentially in the order provided:

```bash
PATCH /api/products/42
{
  "tags": [
    ["clear"],              # 1. Remove all existing tags
    ["link", 1],            # 2. Add tag 1
    ["link", 2],            # 3. Add tag 2
    ["create", {"name": "New Tag"}]  # 4. Create and add new tag
  ]
}
```

**Error responses:**

A well-formed operation that targets a missing record returns a `400 Bad Request`:

```json
// 400 Bad Request - Record not found
{
  "detail": "Record with id=999 not found in Tag"
}
```

A malformed operation (wrong shape or unknown action, e.g. `["link"]` without a value) no longer matches the typed request schema and is rejected by request validation with a `422 Unprocessable Entity`:

```json
// 422 Unprocessable Entity - Invalid operation format
{
  "detail": [
    {
      "type": "...",
      "loc": ["body", "tags", 0],
      "msg": "..."
    }
  ]
}
```

## Data Export

Every model gets automatic export functionality supporting CSV, XLSX, and ODS formats:

```bash
# Export with all features support
GET /api/products/export?format=csv&limit=1000
X-Filter: ["is_active", "=", true]
X-Fields: name,price,category.name
```

## Data Import

The import route reads a CSV, XLSX or ODS file whose first row holds the field names or labels, the columns of `GET /api/products/import/template`:

```bash
POST /api/products/import
Content-Type: multipart/form-data

file=@products.csv
delimiter=;
```

Each row is written through the model's `save()`, as a route write is: its access guards, the visibility of the records it references and its workspace apply. A column of a field the API hides (`exclude`, `secret`) is ignored, never used to find a record either, and a related record is looked up through its model's own query, so a row links only what the caller may read.

A CSV is read as UTF-8, or as cp1252 when it is not valid UTF-8, the encoding of spreadsheets saved on Windows. Its delimiter is detected among `;`, `,`, tab and `|` when `delimiter` is absent; pass it for any other character.

The same helpers serve a route that reads a CSV of its own:

```python
from fastedgy.dataflow import decode_csv_content, detect_csv_delimiter

text = decode_csv_content(await file.read())
delimiter = detect_csv_delimiter(text)
```

## Record Siblings

A detail screen opened from a list steps to the previous and the next record of that list. Enable the action per model:

```python
@api_route_model(siblings=True)
class Product(Model): ...
```

The client sends the filter and the ordering of the list it comes from, and gets the neighbouring ids back, `null` at an end of the list or when the record is outside it, with where the record stands: its `position` in the list, from 1, among its `total` (both `null` outside it):

```bash
GET /api/products/42/siblings?order_by=name:asc
X-Filter: ["category", "=", 3]
```

```json
{"previous": 17, "next": 58, "position": 4, "total": 120}
```

The order is the one the list route returns, `id` breaking the ties, whatever field it sorts on.

## Batch Writes

Every model with the `create`, `patch` or `delete` action also answers the same write on many records at once, in one transaction:

```bash
POST /api/products/batch
[{"name": "Laptop", "price": "999.00"}, {"name": "Phone", "price": "499.00"}]

PATCH /api/products/batch
{"ids": [3, 8, 13], "values": {"is_active": false}}

DELETE /api/products/batch
X-Filter: ["category", "=", 3]
{"except": [8]}
```

A batch names its records by `ids`, or takes every record the `X-Filter` header answers but those of `except`, read as the list route reads them. It is refused whole, nothing written, when a named id is out of reach (404) or when it reaches more records than its bound (422): `ORM_MAX_LIMIT_WRITE` and `ORM_MAX_LIMIT_DELETE`, 10000 by default, 0 for none. `POST` creates one record per item of the body, through the create transformers, bounded by `ORM_MAX_LIMIT_WRITE` too. `POST` and `PATCH` answer the records written, with the fields of `X-Fields`. Disable one with `batch_create=False`, `batch_patch=False` or `batch_delete=False`. A batch route takes the `dependencies` the model gives the route of one record (`create`, `patch`, `delete`), unless it names its own.

`POST /api/products/batch/duplicate` creates a copy of each record of a batch through the model's `duplicate()`, the fields declared copyable and the to-many links carried over. It is off unless the model asks for it:

```python
@api_route_model(batch_duplicate=True)
class Product(Model): ...
```

The metadata of a model lists the actions its routes answer (`actions`), so a client offers on its records the ones it may run.

## Error Handling

Generated endpoints provide consistent error responses:

- **400 Bad Request**: Validation errors with field details
- **404 Not Found**: Item not found
- **403 Forbidden**: Insufficient permissions
- **422 Unprocessable Entity**: Invalid request data

## Admin Routes

Create separate admin endpoints with different permissions:

```python
from fastedgy.api_route_model import admin_api_route_model


@admin_api_route_model()  # Separate from regular routes
class AdminUser(Model):
    username = fields.CharField(max_length=150)
    is_staff = fields.BooleanField(default=False)


# Register on separate admin router
admin_router = APIRouter(prefix="/admin/api", dependencies=[Depends(admin_required)])
register_admin_api_route_models(admin_router)
```

## Performance Optimization

Generated endpoints include automatic optimizations:

- **Query Optimization**: Automatic `select_related()` for filtered/selected relations
- **Memory Management**: [Pagination](../pagination/overview.md) prevents large dataset memory issues
- **Data Transfer**: [Field selection](../fields-selector/overview.md) reduces response size

## Next Steps

Ready for more advanced customization? Check out:

- **[Advanced Usage](advanced.md)** - Custom actions and route customization
- **[View Transformers](../view-transformers/overview.md)** - Data transformation hooks

[Advanced Usage Guide](advanced.md){ .md-button .md-button--primary }
