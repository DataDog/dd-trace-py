// Oracle for the trace-signature POC. writeNodeHash, writeHashField, writeHashUvarint,
// computeDiversityKey and computeSignatureHash are copied verbatim from ddoghq/dd-go (branch prod):
//   trace/apps/trace-router/model/dependency_tree.go
//   trace/apps/trace-router/processors/signature/processor.go
// Only the surrounding types are reduced (no tracepb / tracesignature imports). Reads nested node
// specs as JSON on stdin and prints the Go-computed node hashes and DiversityKey.
package main

import (
	"encoding/binary"
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"strconv"

	"github.com/cespare/xxhash/v2"
)

type NodeKind uint8

type PeerServiceResolutionKey struct {
	KeyWithoutResourceHash string
	ResourceHash           string
	Operation              string
	Resource               string
	Type                   string
}

type nodeHashInput struct {
	env          string
	primaryTags  []string
	kind         NodeKind
	service      string
	resourceHash string
	operation    string
	viewName     string
	keys         []PeerServiceResolutionKey
	children     []uint64
	baseService  string
}

// ---- verbatim from dependency_tree.go ----
func writeNodeHash(h *xxhash.Digest, in nodeHashInput) uint64 {
	h.Reset()

	writeHashField(h, in.env)

	writeHashUvarint(h, len(in.primaryTags))
	for _, tag := range in.primaryTags {
		writeHashField(h, tag)
	}

	writeHashUvarint(h, int(in.kind))

	writeHashField(h, in.service)
	writeHashField(h, in.resourceHash)
	writeHashField(h, in.operation)

	writeHashField(h, in.viewName)

	writeHashUvarint(h, len(in.keys))
	for _, key := range in.keys {
		writeHashField(h, key.KeyWithoutResourceHash)
		writeHashField(h, key.ResourceHash)
		writeHashField(h, key.Operation)
		writeHashField(h, key.Resource)
		writeHashField(h, key.Type)
	}

	slices.Sort(in.children)
	children := slices.Compact(in.children)
	writeHashUvarint(h, len(children))
	var buf [8]byte
	for _, child := range children {
		binary.LittleEndian.PutUint64(buf[:], child)
		h.Write(buf[:])
	}

	if in.baseService != "" {
		writeHashField(h, in.baseService)
	}

	return h.Sum64()
}

func writeHashField(h *xxhash.Digest, s string) {
	writeHashUvarint(h, len(s))
	h.WriteString(s)
}

func writeHashUvarint(h *xxhash.Digest, n int) {
	var buf [binary.MaxVarintLen64]byte
	h.Write(binary.AppendUvarint(buf[:0], uint64(n)))
}

// ---- verbatim from processors/signature/processor.go ----
func computeDiversityKey(rootHashes []uint64) uint64 {
	hasher := xxhash.New()
	var buf [8]byte
	for _, rootHash := range rootHashes {
		binary.LittleEndian.PutUint64(buf[:], rootHash)
		hasher.Write(buf[:])
	}
	return hasher.Sum64()
}

func computeSignatureHash(parentHash, subtreeHash uint64) uint64 {
	if parentHash == 0 {
		return subtreeHash
	}
	var buf [16]byte
	binary.LittleEndian.PutUint64(buf[:8], parentHash)
	binary.LittleEndian.PutUint64(buf[8:], subtreeHash)
	return xxhash.Sum64(buf[:])
}

// ---- POC glue ----
type spec struct {
	Env          string      `json:"env"`
	PrimaryTags  []string    `json:"primary_tags"`
	Kind         uint8       `json:"kind"`
	Service      string      `json:"service"`
	ResourceHash string      `json:"resource_hash"`
	Operation    string      `json:"operation"`
	ViewName     string      `json:"view_name"`
	Keys         [][5]string `json:"keys"`
	Children     []spec      `json:"children"`
}

func hashSpec(h *xxhash.Digest, s spec) uint64 {
	var kids []uint64
	for _, c := range s.Children {
		kids = append(kids, hashSpec(h, c))
	}
	var keys []PeerServiceResolutionKey
	for _, k := range s.Keys {
		keys = append(keys, PeerServiceResolutionKey{k[0], k[1], k[2], k[3], k[4]})
	}
	return writeNodeHash(h, nodeHashInput{
		env: s.Env, primaryTags: s.PrimaryTags, kind: NodeKind(s.Kind), service: s.Service,
		resourceHash: s.ResourceHash, operation: s.Operation, viewName: s.ViewName,
		keys: keys, children: kids,
	})
}

func main() {
	var cases map[string][]spec
	if err := json.NewDecoder(os.Stdin).Decode(&cases); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	type out struct {
		RootHashes   []string `json:"root_hashes"`
		DiversityKey string   `json:"diversity_key"`
	}
	res := map[string]out{}
	h := xxhash.New()
	for name, roots := range cases {
		var hashes []uint64
		for _, r := range roots {
			hashes = append(hashes, hashSpec(h, r))
		}
		var strs []string
		for _, x := range hashes {
			strs = append(strs, strconv.FormatUint(x, 10))
		}
		slices.Sort(hashes)
		hashes = slices.Compact(hashes)
		res[name] = out{strs, strconv.FormatUint(computeDiversityKey(hashes), 10)}
	}
	// keep computeSignatureHash exercised so the verbatim copy is compiled
	_ = computeSignatureHash
	json.NewEncoder(os.Stdout).Encode(res)
}
